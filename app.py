from datetime import date, datetime, timedelta, timezone
import base64
import dataclasses
import enum
from io import BytesIO
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import uuid

from PIL import Image

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
    jsonify,
    send_from_directory,
    send_file,
    has_request_context,
    abort,
    g,
)

import shutil
import tempfile
import pandas as pd
from openpyxl import Workbook
from urllib.parse import urlsplit
import os

from werkzeug.security import check_password_hash, generate_password_hash
import config

try:
    from fido2.server import Fido2Server, reject_cross_origin
    from fido2.utils import websafe_decode
    from fido2.webauthn import (
        AttestedCredentialData,
        AuthenticationResponse,
        AuthenticatorAttachment,
        PublicKeyCredentialRpEntity,
        PublicKeyCredentialUserEntity,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )
except ImportError:
    FIDO2_AVAILABLE = False
else:
    FIDO2_AVAILABLE = True

from config import (
    SECRET_KEY,
    EXCEL_FILE,
    UPLOAD_FOLDER,
    ADMIN_USERNAME,
    ADMIN_PASSWORD_HASH,
    REQUIRED_COLUMNS,
    VAPID_PUBLIC_KEY,
    PRODUCT_IMAGES_DIR,
    THUMBNAILS_DIR,
    MAX_IMAGE_SIZE,
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_MIME_TYPES,
    WEBP_QUALITY,
    IMAGE_MAX_WIDTH,
    THUMBNAIL_WIDTH,
    GALLERY_PAGE_SIZE,
)

IS_PRODUCTION = getattr(
    config,
    "IS_PRODUCTION",
    os.environ.get("GTM_ENV", "development").strip().lower() == "production",
)

import db
import push
import cashbook
import capital
from services import (
    build_product_image_filename,
    delete_product_image_files,
    generate_thumbnail,
    is_allowed_image_file,
    prepare_uploaded_product_image,
    save_image_upload,
    save_product_image,
    validate_image_size,
    validate_product_form,
)

DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(24))

SHOP_TYPE_OPTIONS = [
    ("retail", "Retail shop"),
    ("wholesale", "Wholesale shop"),
    ("area_wholesale", "Area wholesaler"),
    ("trading", "Trading company"),
    ("cosmetics", "Cosmetics"),
    ("cosmetics_wholesale", "Cosmetics wholesaler"),
    ("cold_drinks", "Cold drinks"),
    ("coffee", "Coffee shop"),
    ("tea", "Tea shop"),
    ("food_variety", "Food variety"),
    ("snack", "Snack shop"),
    ("restaurant", "Restaurant"),
    ("entertainment", "Entertainment"),
]
SHOP_TYPE_KEYS = {key for key, _ in SHOP_TYPE_OPTIONS}

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.register_blueprint(cashbook.bp)
app.register_blueprint(capital.bp)
app.config.update(
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
app.config["PRODUCT_IMAGES_DIR"] = PRODUCT_IMAGES_DIR
app.config["THUMBNAILS_DIR"] = THUMBNAILS_DIR
app.config["MAX_IMAGE_SIZE"] = MAX_IMAGE_SIZE
app.config["ALLOWED_IMAGE_EXTENSIONS"] = ALLOWED_IMAGE_EXTENSIONS
app.config["ALLOWED_MIME_TYPES"] = ALLOWED_MIME_TYPES
app.config["WEBP_QUALITY"] = WEBP_QUALITY
app.config["IMAGE_MAX_WIDTH"] = IMAGE_MAX_WIDTH
app.config["THUMBNAIL_WIDTH"] = THUMBNAIL_WIDTH
app.config["GALLERY_PAGE_SIZE"] = GALLERY_PAGE_SIZE

UI_LANGUAGES = {
    "en": "English",
    "my": "မြန်မာ",
    "zh": "中文",
}


@app.context_processor
def inject_ui_language():
    selected = request.cookies.get("gtm_lang", "en")
    if selected not in UI_LANGUAGES:
        selected = "en"
    return {
        "ui_language": selected,
        "ui_languages": UI_LANGUAGES.items(),
    }


@app.context_processor
def inject_app_theme():
    return {"app_theme": db.get_ui_theme()}


# Create the products table (if needed) and, on a brand new database,
# auto-import whatever Excel file is already sitting in uploads/.
db.init_db()


# ------------------------
# Helpers
# ------------------------

def validate_excel(path):

    try:
        df, import_format = db.read_catalog_excel(path)
    except Exception as e:
        return False, str(e)

    required_columns = (
        REQUIRED_COLUMNS
        if import_format == "catalog"
        else [
            "Product ID",
            "Product Name",
            "Category",
            "Unit",
            "Supplier",
            "Stock",
            "Retail",
            "Wholesale",
        ]
    )
    missing = [col for col in required_columns if col not in df.columns]

    if missing:
        return False, f"Missing columns: {', '.join(missing)}"

    if df.empty:
        return False, "No product rows found in the worksheet."

    # Product IDs must be present and unique once spaces and case are
    # ignored. The official catalog export contains legacy filler rows
    # (like a dozen blank Product IDs at the end) and a few accidental
    # duplicates, which would otherwise fail only at SQLite's unique-index
    # layer after the upload has already started.
    seen = {}
    blank_rows = []
    for index, raw in enumerate(df.get("Product ID", []), start=2):
        if raw is None or pd.isna(raw):
            blank_rows.append(index)
            continue

        value = str(raw).strip()
        if not value:
            blank_rows.append(index)
            continue

        normalized = value.replace(" ", "").upper()
        seen.setdefault(normalized, []).append((index, value))

    if blank_rows:
        return False, (
            "Blank Product IDs found in the sheet (rows "
            + ", ".join(str(r) for r in blank_rows[:10])
            + (" ..." if len(blank_rows) > 10 else "")
            + "). Every row must have a real Product ID before import."
        )

    duplicates = {norm: values for norm, values in seen.items() if len(values) > 1}
    if duplicates:
        details = "; ".join(
            f"{norm} ({len(values)} rows: {', '.join(v for _, v in values[:3])}{'...' if len(values) > 3 else ''})"
            for norm, values in sorted(duplicates.items())
        )
        return False, f"Duplicate Product IDs detected after normalizing spaces/case: {details}"

    return True, None


def login_required():
    """Return True for the configured owner or an active staff account."""
    if not has_request_context():
        return False
    return current_staff_user() is not None


def _track_staff_session(user):
    if not has_request_context():
        return True
    expires_at = (
        datetime.now(timezone.utc).timestamp()
        + app.permanent_session_lifetime.total_seconds()
    )
    token = session.get("staff_session_token")
    if not token:
        token = secrets.token_urlsafe(32)
        db.create_staff_session(
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            user.get("id"),
            user.get("username", ADMIN_USERNAME),
            user.get("display_name", user.get("username", ADMIN_USERNAME)),
            _push_device_name(None),
            request.user_agent.string,
            expires_at,
        )
        session["staff_session_token"] = token
        return True
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    if not db.touch_staff_session(
        token_hash,
        user.get("id"),
        user.get("username", ADMIN_USERNAME),
        expires_at,
    ):
        session.clear()
        return False
    return True


_STAFF_PERMISSION_KEYS = frozenset(db.STAFF_PERMISSION_KEYS)

_ENDPOINT_PERMISSIONS = {
    "admin": "dashboard.view",
    "home": "catalog.view",
    "catalog_updates": "catalog.view",
    "product_detail": "catalog.view",
    "gallery_home": "catalog.view",
    "product_thumbnail": "catalog.view",
    "product_images": "catalog.view",
    "gallery_category": "catalog.view",
    "api_prices": "catalog.view",
    "api_product_images": "catalog.view",
    "api_price_history": "catalog.view",
    "api_activity": "catalog.view",
    "api_activity_summary": "catalog.view",
    "api_push_public_key": "catalog.view",
    "api_push_subscribe": "catalog.view",
    "api_push_unsubscribe": "catalog.view",
    "order_submit": "orders.manage",
    "admin_upload_images": "products.manage",
    "admin_clear_thumbnail_cache": "products.manage",
    "admin_products": "products.manage",
    "admin_images": "products.manage",
    "admin_product_add": "products.manage",
    "admin_product_edit": "products.manage",
    "admin_product_pack_link": "products.manage",
    "admin_product_pack_unlink": "products.manage",
    "admin_product_images": "products.manage",
    "admin_product_sellable": "products.manage",
    "admin_supplier_toggle": "products.manage",
    "admin_product_delete": "products.manage",
    "admin_reps": "team.manage",
    "admin_rep_add": "team.manage",
    "admin_rep_edit": "team.manage",
    "admin_rep_delete": "team.manage",
    "admin_ways": "team.manage",
    "admin_way_add": "team.manage",
    "admin_way_delete": "team.manage",
    "admin_way_history": "team.manage",
    "admin_areas": "areas.manage",
    "admin_area_delete": "areas.manage",
    "admin_leader_prices": "leader_prices.view",
    "admin_leader_prices_toggle": "leader_prices.toggle",
    "admin_printers": "orders.manage",
    "admin_business_profile": "business.manage",
    "admin_orders": "orders.manage",
    "admin_deliveries": "deliveries.manage",
    "admin_delivery_assign": "deliveries.manage",
    "admin_delivery_handover_verify": "deliveries.manage",
    "admin_mobile_loadouts": "deliveries.manage",
    "admin_mobile_pending_vouchers": "deliveries.manage",
    "admin_delivery_gps_review": "deliveries.manage",
    "admin_delivery_gps_settings": "deliveries.manage",
    "admin_delivery_gps_mismatch_review": "deliveries.manage",
    "admin_notifications": None,
    "admin_theme": None,
    "admin_returns": "returns.manage",
    "admin_return_check": "returns.manage",
    "admin_outlets": "outlets.manage",
    "admin_outlet_detail": "outlets.manage",
    "admin_outlet_edit": "outlets.manage",
    "admin_outlet_alias_add": "outlets.manage",
    "admin_outlet_alias_delete": "outlets.manage",
    "admin_outlet_merge": "outlets.manage",
    "admin_outlet_duplicate_dismiss": "outlets.manage",
    "admin_outlet_duplicate_restore": "outlets.manage",
    "admin_outlet_location_reset": "outlets.manage",
    "admin_outlet_location_settings": "outlets.manage",
    "admin_sales_report": "sales_report.view",
    "admin_daily_file": None,
    "admin_finance": "finance.manage",
    "admin_expense_edit": "finance.manage",
    "admin_expense_delete": "finance.manage",
    "admin_profit": "finance.manage",
    "admin_analysis": "finance.manage",
    "admin_at_risk": "finance.manage",
    "admin_at_risk_mark": "finance.manage",
    "admin_at_risk_unmark": "finance.manage",
    "admin_at_risk_review_mark": "finance.manage",
    "admin_at_risk_review_unmark": "finance.manage",
    "admin_ask": "finance.manage",
    "admin_insights": "finance.manage",
    "admin_receivables": "finance.manage",
    "admin_receivable_payment_add": "finance.manage",
    "admin_receivable_due_date_set": "finance.manage",
    "admin_receivable_promise_add": "finance.manage",
    "admin_receivable_reminder_add": "finance.manage",
    "admin_tax": "finance.manage",
    "admin_tax_rate": "finance.manage",
    "admin_market_prices": "products.manage",
    "admin_market_price_delete": "products.manage",
    "cashbook.money_page": "finance.manage",
    "cashbook.money_entry_add": "finance.manage",
    "cashbook.money_entry_delete": "finance.manage",
    "cashbook.money_opening_set": "finance.manage",
    "cashbook.cashbox_list": "finance.manage",
    "cashbook.cashbox_day": "finance.manage",
    "cashbook.cashbox_opening_set": "finance.manage",
    "cashbook.cashbox_entry_add": "finance.manage",
    "cashbook.cashbox_entry_delete": "finance.manage",
    "cashbook.cashbox_count": "finance.manage",
    "cashbook.cashbox_verify": "finance.manage",
    "capital.capital_page": "finance.manage",
    "capital.capital_delete": "finance.manage",
    "capital.receivables_page": "finance.manage",
    "capital.payables_page": "finance.manage",
    "capital.loan_detail": "finance.manage",
    "admin_announcements": "communications.manage",
    "admin_announcement_pin": "communications.manage",
    "admin_announcement_delete": "communications.manage",
    "admin_chat": "communications.manage",
    "admin_chat_group": "communications.manage",
    "admin_chat_member_add": "communications.manage",
    "admin_chat_member_remove": "communications.manage",
    "admin_attendance": "attendance.view",
    "admin_attendance_settings": "attendance.view",
    "admin_attendance_holiday_add": "attendance.view",
    "admin_attendance_holiday_delete": "attendance.view",
    "admin_attendance_note_add": "attendance.view",
    "admin_attendance_note_edit": "attendance.view",
    "admin_attendance_note_delete": "attendance.view",
    "admin_backup": "backup.manage",
    "admin_backups": "backup.manage",
    "admin_backup_create": "backup.manage",
    "admin_backup_download": "backup.manage",
    "admin_backup_restore": "backup.manage",
    "admin_backup_restore_upload": "backup.manage",
    "admin_inventory": "inventory.manage",
    "admin_inventory_movement": "inventory.manage",
    "admin_inventory_display_movement": "inventory.manage",
    "admin_inventory_display_all": "inventory.manage",
    "admin_inventory_transfer": "inventory.manage",
    "admin_stock_transfers": "inventory.manage",
    "admin_stock_transfer_detail": "inventory.manage",
    "admin_stock_transfer_action": "inventory.manage",
    "admin_stock_losses": "inventory.manage",
    "admin_stock_places": "inventory.manage",
    "admin_stock_location_create": "inventory.manage",
    "admin_stock_location_edit": "inventory.manage",
    "admin_stock_location_delete": "inventory.manage",
    "admin_expiry": "inventory.manage",
    "admin_stock_counts": "stock_counts.manage",
    "admin_stock_count_create": "stock_counts.manage",
    "admin_stock_count_detail": "stock_counts.manage",
    "admin_stock_count_save": "stock_counts.manage",
    "admin_stock_count_approve": "stock_counts.manage",
    "admin_stock_count_delete": "stock_counts.manage",
    "admin_purchases": "purchases.manage",
    "admin_purchase_order_new": "purchases.manage",
    "admin_purchase_order_detail": "purchases.manage",
    "admin_purchase_order_costing": "purchases.manage",
    "admin_purchase_order_receive": "purchases.manage",
    "admin_purchase_order_check": "purchases.manage",
    "admin_purchase_order_cancel": "purchases.manage",
    "admin_buy_list": "purchases.manage",
    "admin_purchase_request_from_demand": "purchases.manage",
    "admin_purchase_requests": "purchases.manage",
    "admin_purchase_request_new": "purchases.manage",
    "admin_purchase_request_detail": "purchases.manage",
    "admin_purchase_request_update": "purchases.manage",
    "admin_purchase_request_add_line": "purchases.manage",
    "admin_purchase_request_remove_line": "purchases.manage",
    "admin_purchase_request_shipment": "purchases.manage",
    "admin_purchase_request_line_cancel": "purchases.manage",
    "admin_purchase_request_merge": "purchases.manage",
    "admin_purchase_request_cancel": "purchases.manage",
    "admin_purchase_request_close": "purchases.manage",
    "admin_purchase_request_create_order": "purchases.manage",
    "admin_purchase_request_link_order": "purchases.manage",
    "admin_purchase_request_receive": "purchases.manage",
    "admin_purchase_request_direct_adjustment": "settlements.manage",
    "admin_purchase_request_direct_return": "settlements.manage",
    "admin_buy_flow": "purchases.manage",
    "admin_settlements": "settlements.manage",
    "admin_supplier_settlement_create": "settlements.manage",
    "admin_supplier_settlement_detail": "settlements.manage",
    "admin_supplier_settlement_return_add": "settlements.manage",
    "admin_supplier_settlement_return_delete": "settlements.manage",
    "admin_supplier_settlement_adjust": "settlements.manage",
    "admin_supplier_settlement_send": "settlements.manage",
    "admin_supplier_settlement_confirm": "settlements.manage",
    "admin_supplier_settlement_pay": "settlements.manage",
    "admin_supplier_settlement_print": "settlements.manage",
    "admin_purchase_order_prepayment": "settlements.manage",
    "admin_order_detail": "orders.manage",
    "admin_order_invoice": "orders.manage",
    "admin_order_edit": "orders.manage",
    "admin_order_payment_add": "orders.manage",
    "admin_order_payment_delete": "orders.manage",
    "admin_order_status": "orders.manage",
    "admin_order_delete": "orders.manage",
    "export_prices_excel": "catalog_import.manage",
    "export_price_history_excel": "catalog_import.manage",
    "admin_catalog_audit": "catalog_import.manage",
    "upload": "catalog_import.manage",
    "upload_page": "catalog_import.manage",
    "admin_users": "user_management.manage",
    "admin_user_add": "user_management.manage",
    "admin_user_edit": "user_management.manage",
    "admin_departments": "user_management.manage",
    "admin_department_delete": "user_management.manage",
    "admin_roles": "role_management.manage",
    "admin_role_add": "role_management.manage",
    "admin_role_edit": "role_management.manage",
    "admin_role_delete": "role_management.manage",
    "access_denied": None,
}


def current_staff_user():
    if not has_request_context() or session.get("admin") is not True:
        return None

    staff_user_id = session.get("staff_user_id")
    if not staff_user_id:
        user = {
            "id": None,
            "username": session.get("admin_username", ADMIN_USERNAME),
            "display_name": session.get("admin_username", ADMIN_USERNAME),
            "role_name": "owner",
            "role_label": "Owner",
            "active": True,
            "is_legacy_admin": True,
            "permissions": _STAFF_PERMISSION_KEYS,
        }
        return user if _track_staff_session(user) else None

    memo = getattr(g, "_current_staff_user", None)
    if memo and memo.get("id") == staff_user_id:
        return memo

    user = db.get_staff_user(staff_user_id)
    if user is None or not user["active"]:
        session.clear()
        return None
    user.pop("password_hash", None)
    user["is_legacy_admin"] = False
    user["permissions"] = db.get_staff_user_permissions(staff_user_id)
    if not _track_staff_session(user):
        return None
    g._current_staff_user = user
    return user


def has_staff_permission(permission):
    user = current_staff_user()
    return bool(user and permission in user["permissions"])


def _can_manage_owner_accounts(user):
    return bool(
        user
        and (user.get("is_legacy_admin") or user["role_name"] == "owner")
    )


def _staff_stock_locations(user=None):
    user = user or current_staff_user()
    locations = db.get_stock_locations()
    if user and (
        user.get("is_legacy_admin")
        or user.get("role_name") in {"owner", "finance"}
    ):
        return locations
    if not user or not user.get("id"):
        return []
    allowed_ids = set(
        db.get_staff_user_accessible_stock_location_ids(user["id"])
    )
    return [location for location in locations if location["id"] in allowed_ids]


def _require_stock_location_access(location_id):
    try:
        location_id = int(location_id)
    except (TypeError, ValueError):
        abort(403)
    if not any(
        location["id"] == location_id
        for location in _staff_stock_locations()
    ):
        abort(403)
    return location_id


def _require_supplier_settlement_location_access(settlement_id):
    location_id = db.get_supplier_settlement_location_id(settlement_id)
    if location_id is not None:
        _require_stock_location_access(location_id)
    return location_id


def _owner_role_id():
    return next(
        (role["id"] for role in db.get_staff_roles() if role["name"] == "owner"),
        None,
    )


def _finance_role_id():
    return next(
        (role["id"] for role in db.get_staff_roles() if role["name"] == "finance"),
        None,
    )


def _safe_local_next(destination):
    try:
        parsed = urlsplit(destination or "")
    except ValueError:
        return ""
    if (
        not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or parsed.scheme
        or parsed.netloc
        or "\\" in parsed.path
        or any(ord(char) < 32 for char in destination or "")
    ):
        return ""
    safe_destination = parsed.path
    if parsed.query:
        safe_destination += f"?{parsed.query}"
    if parsed.fragment:
        safe_destination += f"#{parsed.fragment}"
    return safe_destination


def _default_staff_destination(user):
    permission_destinations = (
        ("dashboard.view", "admin"),
        ("products.manage", "admin_products"),
        ("orders.manage", "admin_orders"),
        ("deliveries.manage", "admin_deliveries"),
        ("returns.manage", "admin_returns"),
        ("outlets.manage", "admin_outlets"),
        ("sales_report.view", "admin_sales_report"),
        ("finance.manage", "admin_finance"),
        ("inventory.manage", "admin_inventory"),
        ("stock_counts.manage", "admin_stock_counts"),
        ("purchases.manage", "admin_purchases"),
        ("settlements.manage", "admin_settlements"),
        ("team.manage", "admin_reps"),
        ("attendance.view", "admin_attendance"),
        ("communications.manage", "admin_announcements"),
        ("backup.manage", "admin_backup"),
        ("user_management.manage", "admin_users"),
        ("role_management.manage", "admin_roles"),
        ("catalog_import.manage", "admin_catalog_audit"),
        ("catalog.view", "home"),
    )
    for permission, endpoint in permission_destinations:
        if permission in user["permissions"]:
            return url_for(endpoint)
    return url_for("access_denied")


@app.context_processor
def inject_staff_user():
    user = current_staff_user()
    notification_unread_count = 0
    announcement_unread_count = 0
    if user and "orders.manage" in user["permissions"]:
        staff_key = (
            "legacy-owner"
            if user["is_legacy_admin"]
            else f"staff:{user['id']}"
        )
        notification_unread_count = db.get_staff_notification_unread_count(
            staff_key
        )
    if user and user.get("id") and user.get("role_name") != "owner":
        announcement_unread_count = db.get_team_announcement_unread_count(
            user["id"]
        )
    return {
        "current_staff": user,
        "printer_user_key": current_printer_user_key(),
        "staff_can": has_staff_permission,
        "notification_unread_count": notification_unread_count,
        "announcement_unread_count": announcement_unread_count,
        "staff_landing_url": (
            _default_staff_destination(user) if user else url_for("login")
        ),
    }


@app.before_request
def enforce_staff_login_and_permissions():
    endpoint = request.endpoint
    if endpoint == "static":
        if not request.path.startswith("/static/product-images/"):
            return None
        user = current_staff_user()
        if user is None:
            return jsonify({"error": "Authentication required."}), 401
        if "catalog.view" not in user["permissions"]:
            abort(403)
        g.private_staff_response = True
        return None

    shop_public_endpoints = {
        "shop_login",
        "shop_logout",
        "shop_login_begin",
        "shop_login_finish",
        "shop_passkey_setup",
        "shop_passkey_setup_begin",
        "shop_passkey_setup_finish",
    }
    shop_account_endpoints = {
        "shop_home",
        "shop_catalog",
        "shop_order_submit",
        "shop_offline_order_sync",
        "shop_orders",
        "shop_order_detail",
    }
    if endpoint == "shop_offline_shell":
        return None
    if endpoint in shop_public_endpoints:
        if endpoint in {
            "shop_login_begin",
            "shop_login_finish",
            "shop_passkey_setup",
            "shop_passkey_setup_begin",
            "shop_passkey_setup_finish",
        }:
            g.private_staff_response = True
        return None
    if endpoint in shop_account_endpoints:
        account_id = session.get("shop_account_id")
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            account_id = 0
        account = db.get_shop_account_by_id(account_id) if account_id else None
        if (
            account is None
            or not account["active"]
            or account["session_version"] != session.get("shop_session_version")
            or not db.touch_shop_session(
                account_id,
                session.get("shop_session_version"),
                session.get("shop_session_token"),
            )
        ):
            session.pop("shop_account_id", None)
            session.pop("shop_session_version", None)
            session.pop("shop_session_token", None)
            return redirect(url_for("shop_login"))
        g.shop_account = account
        g.private_staff_response = True
        return None

    if (
        endpoint in {
            "static",
            "login",
            "first_run_setup",
            "logout",
            "set_language",
            "sw",
            "api_mobile_login",
        }
        or request.path.startswith("/api/mobile/")
    ):
        return None

    user = current_staff_user()
    if user is None:
        if request.is_json or request.path.startswith("/api/"):
            return jsonify({"error": "Authentication required."}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))

    permission = _ENDPOINT_PERMISSIONS.get(endpoint, "admin.access")
    if permission and permission not in user["permissions"]:
        abort(403)
    g.private_staff_response = True
    return None


@app.after_request
def prevent_private_response_http_caching(response):
    if getattr(g, "private_staff_response", False):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Cookie"
    return response


def require_admin():
    """Redirect unauthenticated users to the login page."""
    if not login_required():
        return redirect(url_for("login"))
    return None


def get_json_payload():
    """Return a JSON body as a dict, or an empty dict when the body is missing or invalid."""
    payload = request.get_json(silent=True) or {}
    return payload if isinstance(payload, dict) else {}


def get_mobile_rep():
    """Resolve the active rep represented by a mobile Bearer token."""
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    rep = db.get_mobile_rep_by_token_hash(token_hash)
    if rep is not None:
        db.touch_mobile_device(token_hash)
    return rep


def _push_user_key(user):
    if user.get("id") is not None:
        return f"staff:{user['id']}"
    return f"owner:{user.get('username', ADMIN_USERNAME)}"


def _push_device_name(raw_name):
    if raw_name is not None:
        if not isinstance(raw_name, str):
            raise ValueError("Device name must be text.")
        name = raw_name.strip()
        if len(name) > 40:
            raise ValueError("Device names must be 40 characters or fewer.")
        if name:
            return name
    agent = request.user_agent
    parts = [part for part in (agent.browser, agent.platform) if part]
    return " ".join(parts)[:40] or "Browser"


def current_printer_user_key():
    user = current_staff_user()
    if user is None:
        return ""
    if user.get("id") is not None:
        return f"staff:{user['id']}"
    return f"legacy:{user.get('username') or ADMIN_USERNAME}"


def requested_printer_device_key():
    device_key = (
        request.args.get("d")
        or request.form.get("device_key")
        or request.cookies.get("gtm_device")
        or ""
    ).strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", device_key):
        return "this-device"
    return device_key


def _messenger_signature_valid(secret, payload, header):
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def _send_messenger_text(chat_user_id, text):
    config_values = db.get_messenger_config()
    token = config_values["page_token"]
    if not token or not chat_user_id:
        return False
    import urllib.error
    import urllib.request

    body = json.dumps({
        "recipient": {"id": chat_user_id},
        "message": {"text": str(text or "")[:2000]},
        "messaging_type": "RESPONSE",
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://graph.facebook.com/v26.0/me/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return 200 <= response.status < 300
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
        app.logger.warning("Messenger message send failed.")
        return False


def _messenger_cart_lines(chat_user_id, link):
    state = db.get_messenger_chat_session(chat_user_id)
    if state is None:
        return None, []
    cart_lines = []
    for item in state["cart"]:
        try:
            product_pk = int(item["product_pk"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            continue
        product = db.get_messenger_products(
            str(item.get("product_id", product_pk)), link["outlet_id"], limit=8
        )
        exact = next(
            (
                row for row in product
                if row["product_id"].casefold()
                == str(item.get("product_id", "")).casefold()
            ),
            None,
        )
        if exact and quantity > 0:
            cart_lines.append({
                "product_pk": product_pk,
                "product_id": exact["product_id"],
                "product_name": exact["product_name"],
                "unit": exact["unit"],
                "quantity": quantity,
                "tier": exact["tier"],
                "unit_price": float(exact["price"]),
            })
    return state, cart_lines


def _messenger_help_text():
    return (
        "GTM shop assistant\n"
        "Commands:\n"
        "search <name or SKU> — find products\n"
        "add <SKU> <quantity> — add to cart\n"
        "cart — review current prices\n"
        "remove <SKU> — remove an item\n"
        "clear — empty the cart\n"
        "stop / start — manage price and availability notices\n"
        "confirm — submit the order"
    )


def _notify_messenger_catalog_change(event, product_name, retail=0, wholesale=0):
    headers = {
        "price": "Product price updated:",
        "new": "New product available:",
        "closed": "Product sales paused:",
        "reopened": "Product available again:",
    }
    if event not in headers:
        return 0
    sent = 0
    for link in db.get_messenger_links():
        if not link["subscribed"]:
            continue
        message = f"{headers[event]}\n{product_name}"
        if event == "price":
            tier = db.shop_price_tier(link["shop_type"]) or "retail"
            price = wholesale if tier == "wholesale" else retail
            if price and price > 0:
                message += f"\n{tier.title()}: {price:g} Ks"
        if _send_messenger_text(link["chat_user_id"], message):
            sent += 1
    return sent


def _handle_messenger_text(chat_user_id, text):
    text = str(text or "").strip()
    if not text:
        return
    link = db.get_messenger_link(chat_user_id)
    if link is None:
        if not re.fullmatch(r"\d{6}", text):
            _send_messenger_text(
                chat_user_id,
                "This chat is not linked to a shop. Ask the office for a link code and send the 6-digit code here.",
            )
            return
        status, outlet = db.link_messenger_outlet(text, chat_user_id)
        messages = {
            "invalid": "That link code is invalid or expired. Ask the office for a new code.",
            "already": "This Messenger account is already linked to a shop.",
            "taken": "That shop is already linked to another Messenger account.",
        }
        _send_messenger_text(
            chat_user_id,
            f"Linked to {outlet['outlet_name']}. Send “help” to see order commands."
            if status == "linked"
            else messages[status],
        )
        return

    folded = text.casefold()
    state, cart = _messenger_cart_lines(chat_user_id, link)
    idempotency_key = state["idempotency_key"] if state else ""
    if folded in {"help", "menu"}:
        _send_messenger_text(chat_user_id, _messenger_help_text())
        return
    if folded == "stop":
        db.set_messenger_subscription(chat_user_id, False)
        _send_messenger_text(chat_user_id, "Product update notifications are turned off. Send “start” to turn them back on.")
        return
    if folded == "start":
        if not link["subscribed"]:
            db.set_messenger_subscription(chat_user_id, True)
            _send_messenger_text(chat_user_id, "Product update notifications are turned on.")
        else:
            _send_messenger_text(chat_user_id, _messenger_help_text())
        return
    if folded == "clear":
        db.save_messenger_chat_session(chat_user_id, link["outlet_id"], [])
        _send_messenger_text(chat_user_id, "Cart cleared.")
        return
    if folded == "cart":
        if not cart:
            _send_messenger_text(chat_user_id, "Your cart is empty. Search for a product first.")
            return
        total = sum(line["quantity"] * line["unit_price"] for line in cart)
        summary = "\n".join(
            f"{line['product_id']} — {line['product_name']} × {line['quantity']} "
            f"@ {line['unit_price']:g} Ks"
            for line in cart
        )
        _send_messenger_text(
            chat_user_id,
            f"{summary}\nTotal: {total:g} Ks\nSend “confirm” to submit.",
        )
        return
    if folded.startswith("search "):
        search = text[7:].strip()
        products = db.get_messenger_products(search, link["outlet_id"], limit=8)
        if not products:
            _send_messenger_text(chat_user_id, "No matching sellable products. Try a SKU or another name.")
            return
        results = "\n".join(
            f"{product['product_id']} — {product['product_name']} "
            f"({product['unit'] or 'unit'}), {product['price']:g} Ks "
            f"{product['tier']}"
            for product in products
        )
        _send_messenger_text(
            chat_user_id,
            f"Products:\n{results}\nAdd one with: add <SKU> <quantity>",
        )
        return
    if folded.startswith("add "):
        try:
            sku, raw_quantity = text[4:].rsplit(None, 1)
            quantity = int(raw_quantity)
        except (ValueError, TypeError):
            _send_messenger_text(chat_user_id, "Use: add <SKU> <quantity>")
            return
        if not 1 <= quantity <= 999:
            _send_messenger_text(chat_user_id, "Quantity must be between 1 and 999.")
            return
        products = db.get_messenger_products(sku, link["outlet_id"], limit=8)
        product = next(
            (
                row for row in products
                if row["product_id"].casefold() == sku.casefold()
            ),
            None,
        )
        if product is None:
            _send_messenger_text(chat_user_id, "No exact sellable SKU match. Search first.")
            return
        current = next(
            (
                item for item in cart
                if item["product_id"].casefold() == product["product_id"].casefold()
            ),
            None,
        )
        if current:
            current["quantity"] += quantity
            if current["quantity"] > 999:
                _send_messenger_text(chat_user_id, "A product quantity cannot exceed 999.")
                return
        else:
            if len(cart) >= 20:
                _send_messenger_text(chat_user_id, "A cart can contain at most 20 product lines.")
                return
            cart.append({
                "product_pk": product["id"],
                "product_id": product["product_id"],
                "quantity": quantity,
            })
        db.save_messenger_chat_session(
            chat_user_id, link["outlet_id"], cart, idempotency_key
        )
        _send_messenger_text(
            chat_user_id,
            f"Added {product['product_id']} × {quantity}. Send “cart” to review.",
        )
        return
    if folded.startswith("remove "):
        sku = text[7:].strip().casefold()
        updated = [
            item for item in cart
            if str(item.get("product_id", "")).casefold() != sku
        ]
        if len(updated) == len(cart):
            _send_messenger_text(chat_user_id, "That SKU is not in your cart.")
            return
        db.save_messenger_chat_session(
            chat_user_id, link["outlet_id"], updated
        )
        _send_messenger_text(chat_user_id, "Product removed from your cart.")
        return
    if folded == "confirm":
        if not cart:
            _send_messenger_text(chat_user_id, "Your cart is empty.")
            return
        if not idempotency_key:
            idempotency_key = f"messenger:{chat_user_id}:{uuid.uuid4()}"
            db.save_messenger_chat_session(
                chat_user_id, link["outlet_id"], state["cart"], idempotency_key
            )
        try:
            order_id, total_retail, total_wholesale = db.create_order(
                f"Messenger: {link['outlet_name']}",
                [
                    {
                        "product_pk": line["product_pk"],
                        "quantity": line["quantity"],
                    }
                    for line in cart
                ],
                link["outlet_name"],
                idempotency_key=idempotency_key,
                source="messenger",
                messenger_outlet_id=link["outlet_id"],
            )
        except ValueError as exc:
            _send_messenger_text(chat_user_id, f"Could not submit order: {exc}")
            return
        tier = db.shop_price_tier(link["shop_type"]) or "retail"
        total = total_wholesale if tier == "wholesale" else total_retail
        db.save_messenger_chat_session(chat_user_id, link["outlet_id"], [])
        _send_messenger_text(
            chat_user_id,
            f"Order submitted: #{order_id}\nTotal: {total:g} Ks\nThe office will confirm delivery.",
        )
        return
    _send_messenger_text(chat_user_id, _messenger_help_text())


def _require_messenger_admin():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    user = current_staff_user()
    if user:
        if not user.get("is_legacy_admin") and user.get("role_name") != "owner":
            abort(403)
    elif not session.get("admin"):
        abort(403)
    return None


@app.route("/webhook/messenger", methods=["GET", "POST"])
def webhook_messenger():
    config_values = db.get_messenger_config()
    if request.method == "GET":
        mode = request.args.get("hub.mode", "")
        token = request.args.get("hub.verify_token", "")
        challenge = request.args.get("hub.challenge", "")
        expected = config_values["verify_token"]
        if (
            mode == "subscribe"
            and expected
            and token
            and hmac.compare_digest(token, expected)
        ):
            return challenge, 200, {"Content-Type": "text/plain"}
        return "forbidden", 403, {"Content-Type": "text/plain"}

    raw_payload = request.get_data()
    if not _messenger_signature_valid(
        config_values["app_secret"],
        raw_payload,
        request.headers.get("X-Hub-Signature-256", ""),
    ):
        return jsonify({"ok": False}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": True})
    entries = payload.get("entry", [])
    if not isinstance(entries, list):
        return jsonify({"ok": True})
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        messages = entry.get("messaging", [])
        if not isinstance(messages, list):
            continue
        for event in messages:
            if not isinstance(event, dict):
                continue
            sender = event.get("sender") or {}
            if not isinstance(sender, dict):
                continue
            chat_user_id = str(sender.get("id") or "")
            if not chat_user_id:
                continue
            message = event.get("message") or {}
            if not isinstance(message, dict):
                message = {}
            quick_reply = message.get("quick_reply") or {}
            if not isinstance(quick_reply, dict):
                quick_reply = {}
            postback = event.get("postback") or {}
            if not isinstance(postback, dict):
                postback = {}
            text = (
                message.get("text")
                or quick_reply.get("payload")
                or postback.get("payload")
                or ""
            )
            message_id = message.get("mid")
            event_id = (
                message_id
                if isinstance(message_id, str) and message_id
                else f"pb:{chat_user_id}:{event.get('timestamp', '')}:{text}"
            )
            if len(event_id) > 255:
                event_id = "sha256:" + hashlib.sha256(
                    event_id.encode("utf-8")
                ).hexdigest()
            try:
                if not db.claim_messenger_event(event_id):
                    continue
                _handle_messenger_text(chat_user_id, text)
            except Exception:
                app.logger.exception("Messenger webhook event processing failed.")
    return jsonify({"ok": True})


@app.route("/admin/integrations/messenger", methods=["GET", "POST"])
def admin_messenger_settings():
    redirect_response = _require_messenger_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        action = request.form.get("action", "save")
        actor = session.get("admin_username", "owner")
        if action == "test":
            links = db.get_messenger_links()
            if not links:
                flash("Link an outlet before sending a test message.", "warning")
            elif _send_messenger_text(
                links[0]["chat_user_id"], "GTM Messenger connection test."
            ):
                flash(f"Test message sent to {links[0]['outlet_name']}.", "success")
            else:
                flash("Test message failed. Check the Page access token and Page setup.", "danger")
            return redirect(url_for("admin_messenger_settings"))
        if action == "issue":
            try:
                result = db.issue_messenger_link_code(
                    request.form.get("outlet_id", ""),
                    actor=actor,
                )
            except ValueError as exc:
                flash(str(exc), "danger")
            else:
                flash(
                    f"Link code for {result['outlet_name']}: {result['code']} "
                    f"(expires {result['expires_at']} UTC).",
                    "success",
                )
            return redirect(url_for("admin_messenger_settings"))
        if action != "save":
            abort(400)
        try:
            db.save_messenger_config(
                {
                    "page_id": request.form.get("page_id", ""),
                    "page_token": request.form.get("page_token", ""),
                    "app_secret": request.form.get("app_secret", ""),
                    "verify_token": request.form.get("verify_token", ""),
                },
                actor=actor,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Messenger settings saved. Blank secret fields keep their saved values.", "success")
        return redirect(url_for("admin_messenger_settings"))

    config_values = db.get_messenger_config()
    masked = {
        key: (f"••••{value[-4:]}" if value else "Not configured")
        for key, value in config_values.items()
    }
    return render_template(
        "admin_messenger_settings.html",
        config_status=masked,
        outlets=db.get_all_outlets(),
        links=db.get_messenger_links(),
        webhook_url=request.url_root.rstrip("/") + url_for("webhook_messenger"),
    )


@app.route(
    "/admin/integrations/messenger/outlets/<int:outlet_id>/unlink",
    methods=["POST"],
)
def admin_messenger_unlink(outlet_id):
    redirect_response = _require_messenger_admin()
    if redirect_response is not None:
        return redirect_response
    if db.unlink_messenger_outlet(outlet_id):
        flash("Messenger shop link removed.", "success")
    else:
        flash("This outlet does not have a Messenger link.", "warning")
    return redirect(url_for("admin_messenger_settings"))


def _shop_webauthn_server():
    if not FIDO2_AVAILABLE:
        return None
    rp_id = request.host.partition(":")[0].strip(".").lower()
    if not rp_id:
        return None
    return Fido2Server(
        PublicKeyCredentialRpEntity(id=rp_id, name="GTM Catalog"),
        attestation="none",
        verify_top_origin=reject_cross_origin,
    )


def _webauthn_jsonable(options):
    value = dataclasses.asdict(options)
    if "public_key" in value:
        value = value["public_key"]

    def camel_case(key):
        pieces = key.split("_")
        return pieces[0] + "".join(piece[:1].upper() + piece[1:] for piece in pieces[1:])

    def convert(item):
        if isinstance(item, (bytes, bytearray)):
            return base64.urlsafe_b64encode(bytes(item)).rstrip(b"=").decode("ascii")
        if isinstance(item, enum.Enum):
            return item.value
        if dataclasses.is_dataclass(item):
            item = dataclasses.asdict(item)
        if isinstance(item, dict):
            return {
                camel_case(key): convert(value)
                for key, value in item.items()
                if value is not None
            }
        if isinstance(item, (list, tuple)):
            return [convert(value) for value in item]
        if item is None or isinstance(item, (bool, int, float, str)):
            return item
        raise TypeError(f"Unsupported WebAuthn option value: {type(item).__name__}")

    return convert(value)


def _start_shop_session(shop_account_id, session_version):
    language = session.get("lang")
    session.clear()
    if language in UI_LANGUAGES:
        session["lang"] = language
    session_token = secrets.token_urlsafe(32)
    db.create_shop_session(
        shop_account_id,
        session_version,
        session_token,
        app.permanent_session_lifetime.total_seconds(),
        request.headers.get("User-Agent", ""),
    )
    session["shop_account_id"] = shop_account_id
    session["shop_session_version"] = session_version
    session["shop_session_token"] = session_token
    session.permanent = True


def _validate_mobile_visit_location(location):
    if location is None:
        return None
    if not isinstance(location, dict):
        raise ValueError("Visit location must be an object.")

    coordinates = {}
    for field in ("latitude", "longitude", "accuracy"):
        raw_value = location.get(field)
        if isinstance(raw_value, bool):
            raise ValueError("Visit location contains invalid coordinates.")
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            raise ValueError("Visit location contains invalid coordinates.") from None
        if not math.isfinite(value):
            raise ValueError("Visit location contains invalid coordinates.")
        coordinates[field] = value

    if (
        not -90 <= coordinates["latitude"] <= 90
        or not -180 <= coordinates["longitude"] <= 180
        or coordinates["accuracy"] < 0
    ):
        raise ValueError("Visit location is outside valid coordinate ranges.")
    return coordinates


# Product images live in static/product-images/, named to match the
# business Product ID with spaces stripped (e.g. "GTM - 0001" -> looks
# for GTM-0001.jpg / .jpeg / .png / .webp). No upload UI, no database
# column for the path - you just drop a correctly-named file in and it
# appears; if none exists, the detail page shows a placeholder instead.
PRODUCT_IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp"]


def product_photo_slug(business_product_id):
    slug = (business_product_id or "").replace(" ", "").strip()
    if not slug:
        return ""
    return slug.upper()


def build_product_image_filename(business_product_id):
    slug = product_photo_slug(business_product_id)
    if not slug:
        return ""
    return f"{slug}.webp"


def is_allowed_image_file(file):
    """Validate both extension and MIME type."""
    if not file or not getattr(file, "filename", None):
        return False, "No file selected"

    ext = (file.filename.rsplit(".", 1)[-1] if "." in file.filename else "").lower()
    if ext not in app.config["ALLOWED_IMAGE_EXTENSIONS"]:
        return False, f"Invalid format. Allowed: {', '.join(sorted(app.config['ALLOWED_IMAGE_EXTENSIONS']))}"

    if file.mimetype not in app.config["ALLOWED_MIME_TYPES"]:
        return False, f"Invalid MIME type: {file.mimetype or 'unknown'}"

    return True, None


def validate_image_size(file):
    try:
        file.seek(0, os.SEEK_END)
        size = file.tell()
        if hasattr(file, "seek"):
            try:
                file.seek(0)
            except Exception:
                pass
    except (AttributeError, OSError):
        if hasattr(file, "read"):
            pos = None
            try:
                pos = file.tell()
            except Exception:
                pass
            data = file.read()
            size = len(data)
            if pos is not None:
                try:
                    file.seek(pos)
                except Exception:
                    pass
            if hasattr(file, "seek"):
                try:
                    file.seek(0)
                except Exception:
                    pass
        else:
            return False, "Unsupported file object"

    if size > app.config["MAX_IMAGE_SIZE"]:
        return False, f"File too large: {size / 1024 / 1024:.1f} MB (max {app.config['MAX_IMAGE_SIZE'] / 1024 / 1024:.0f} MB)"

    return True, None


def compress_to_webp(file_obj, max_width=None, quality=None):
    max_width = max_width or app.config.get("IMAGE_MAX_WIDTH", 1200)
    quality = quality or app.config.get("WEBP_QUALITY", 80)

    file_obj.seek(0)
    img = Image.open(file_obj)

    if img.width > max_width:
        ratio = max_width / img.width
        new_height = int(img.height * ratio)
        img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

    if img.mode in ("RGBA", "LA", "P"):
        if img.mode == "P":
            img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "RGBA":
            alpha = img.split()[-1]
            background.paste(img, mask=alpha)
        else:
            background.paste(img)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    output = BytesIO()
    img.save(output, format="WEBP", quality=quality, method=6)
    output.seek(0)
    return output


def generate_thumbnail(product_id):
    """Generate and cache a 400px-wide thumbnail for a product image."""
    product_id = (product_id or "").strip()
    if not product_id:
        return None

    full_name = None
    for ext in PRODUCT_IMAGE_EXTENSIONS:
        candidate = os.path.join(app.config["PRODUCT_IMAGES_DIR"], f"{product_id}{ext}")
        if os.path.isfile(candidate):
            full_name = candidate
            break

    if not full_name:
        return None

    thumb_dir = app.config["THUMBNAILS_DIR"]
    os.makedirs(thumb_dir, exist_ok=True)
    thumb_path = os.path.join(thumb_dir, f"{product_id}.webp")

    with Image.open(full_name) as img:
        width = app.config.get("THUMBNAIL_WIDTH", 400)
        if img.width > width:
            ratio = width / img.width
            new_height = int(img.height * ratio)
            img = img.resize((width, new_height), Image.Resampling.LANCZOS)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        if img.mode == "RGBA":
            background = Image.new("RGB", img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[-1])
            img = background
        img.save(thumb_path, format="WEBP", quality=app.config.get("WEBP_QUALITY", 80), method=6)

    return thumb_path


def prepare_uploaded_product_image(file, product_id):
    """Return (compressed_bytesio, target_filename) for a product image.

    The uploaded file's original client-side name is intentionally ignored.
    The server always renames it to the canonical GTM-####.webp target.
    """
    if not file or not getattr(file, "filename", None):
        raise ValueError("No file selected")

    is_valid, msg = is_allowed_image_file(file)
    if not is_valid:
        raise ValueError(msg)

    is_ok, msg = validate_image_size(file)
    if not is_ok:
        raise ValueError(msg)

    target_filename = build_product_image_filename(product_id)
    if not target_filename:
        raise ValueError("Product ID is required to save an image")

    compressed = compress_to_webp(file)
    return compressed, target_filename


def save_product_image(file, product_id):
    compressed, filename = prepare_uploaded_product_image(file, product_id)
    target_path = os.path.join(app.config["PRODUCT_IMAGES_DIR"], filename)

    with open(target_path, "wb") as fh:
        fh.write(compressed.getvalue())

    return filename


def find_product_image(business_product_id):
    """Returns the static-relative path to a product's image if one
    exists on disk, e.g. 'product-images/GTM-0001.jpg' - or None."""

    slug = product_photo_slug(business_product_id)
    if not slug:
        return None

    images_dir = app.config["PRODUCT_IMAGES_DIR"]

    for ext in PRODUCT_IMAGE_EXTENSIONS:
        candidate = os.path.join(images_dir, slug + ext)
        if os.path.isfile(candidate):
            return f"product-images/{slug}{ext}"

    return None


# Gallery mode (browsing-only, Photos-app-style second view alongside
# List) - Level 1's category cards need, per category, the first 4
# products (id ASC, same ordering db.get_all_products() already uses)
# that actually have a resolvable image - skipping any without one so a
# category's cover never shows broken/placeholder tiles mixed with real
# photos.
def get_category_covers(all_products, category, limit=4):
    """Returns (cover_products, total_count, oos_count) for one category.
    cover_products is a list of up to `limit` product dicts (with an added
    'image_path' key) - the first ones in id order that have a real image
    on disk. total_count is every product in the category, regardless of
    image. oos_count is how many of those are Out Of Stock, so the gallery
    category card can surface stock status without opening the category."""

    in_category = [p for p in all_products if p["Category"] == category]
    oos_count = sum(1 for p in in_category if p["Status"].lower() == "out of stock")

    covers = []
    for p in in_category:
        image_path = find_product_image(p["Product ID"])
        if image_path:
            covers.append({**p, "image_path": image_path})
            if len(covers) >= limit:
                break

    return covers, len(in_category), oos_count


def notify_activity_since(before_id):
    """Call right after a db write that might have logged activity_log
    rows (add_product / update_product / import_excel_into_db). Diffs
    against the id snapshot taken right before that write and pushes a
    notification for whatever actually got logged - reuses
    _log_price_change/_log_status_change's own "did it actually change"
    checks (already applied inside db.py) rather than re-deciding that
    here, and never fires a push if nothing really changed."""
    events = db.get_activity_after(before_id)
    push.notify_new_activity(events)


def product_form_to_dict(form):

    def to_float(value, default=0.0):
        value = str(value or "").replace(",", "").strip()
        if not value:
            return default
        try:
            number = float(value)
        except (TypeError, ValueError):
            return value
        return number if math.isfinite(number) else value

    def to_int(value):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0

    return {
        "product_id": form.get("product_id", "").strip(),
        "product_name": form.get("product_name", "").strip(),
        "upc": to_int(form.get("upc", 0)),
        "unit": form.get("unit", "-").strip() or "-",
        "retail": to_float(form.get("retail", 0)),
        "wholesale": to_float(form.get("wholesale", 0)),
        "base_price": to_float(form.get("base_price", 0)),
        "actual_base": to_float(form.get("actual_base"), default=None),
        "b2c": to_float(form.get("b2c", 0)),
        "risk_pct": to_float(form.get("risk_pct", 0)),
        "category": form.get("category", "General").strip() or "General",
        "status": form.get("status", "In Stock").strip() or "In Stock",
        "description": form.get("description", "").strip(),
        "supplier": form.get("supplier", "").strip(),
    }


def product_record_to_db_payload(product, overrides=None):
    payload = {
        "product_id": product.get("Product ID") or product.get("product_id", ""),
        "product_name": product.get("Product Name") or product.get("product_name", ""),
        "upc": product.get("UPC", product.get("upc", 0)),
        "unit": product.get("Unit") or product.get("unit", "-"),
        "retail": product.get("Retail", product.get("retail", 0)),
        "wholesale": product.get("Wholesale", product.get("wholesale", 0)),
        "category": product.get("Category") or product.get("category", "General"),
        "status": product.get("Status") or product.get("status", "In Stock"),
        "description": product.get("Description") or product.get("description", ""),
        "supplier": product.get("Supplier") or product.get("supplier", ""),
        "has_image": bool(product.get("has_image", False)),
    }
    if overrides:
        payload.update(overrides)
    return payload


# ------------------------
# Public Routes
# ------------------------

@app.route("/")
def home():

    products = db.get_all_products(catalog_only=True)
    categories = db.get_categories(catalog_only=True)
    reps = db.get_active_reps()

    return render_template(
        "index.html",
        items=products,
        categories=categories,
        reps=reps
    )


@app.route("/updates")
def catalog_updates():
    return render_template("catalog_updates.html")


@app.route("/product/<product_id_slug>")
def product_detail(product_id_slug):

    # Catalog access is protected by the staff permission gate.
    product = db.get_product_by_business_id(product_id_slug)

    if product is None:
        # Not a flash+redirect like the admin 404s - a rep tapping a
        # stale/offline-cached link should get a clear "not found" page,
        # not silently bounced back to the catalog.
        return render_template("product_not_found.html", slug=product_id_slug), 404

    image_path = find_product_image(product["Product ID"])
    reps = db.get_active_reps()

    return render_template(
        "product_detail.html",
        p=product,
        image_path=image_path,
        reps=reps
    )


@app.route("/gallery")
def gallery_home():

    # Level 1: category cards with a 4-photo collage cover each. Catalog
    # permission is enforced by the staff gate. Add-to-order is out of scope
    # for Gallery entirely (browsing-only), so this route
    # doesn't need reps/cart data the way home()/product_detail() do.
    all_products = db.get_all_products(catalog_only=True)
    categories = db.get_categories(catalog_only=True)

    category_cards = []
    for cat in categories:
        covers, total_count, oos_count = get_category_covers(all_products, cat)
        category_cards.append({
            "name": cat,
            "covers": covers,
            "total_count": total_count,
            "oos_count": oos_count,
        })

    return render_template("gallery.html", category_cards=category_cards)


@app.route("/thumbnails/<product_id>.webp")
def product_thumbnail(product_id):
    thumb_path = os.path.join(app.config["THUMBNAILS_DIR"], f"{product_id}.webp")
    if os.path.exists(thumb_path):
        response = send_file(thumb_path, mimetype="image/webp")
        response.headers["Cache-Control"] = "public, max-age=604800"
        return response

    try:
        generated = generate_thumbnail(product_id)
    except Exception as exc:
        app.logger.error("Thumbnail generation failed for %s: %s", product_id, exc)
        return "", 500

    if generated is None:
        return "", 404

    response = send_file(generated, mimetype="image/webp")
    response.headers["Cache-Control"] = "public, max-age=604800"
    return response


@app.route("/gallery/<category>")
def gallery_category(category):

    categories = db.get_categories(catalog_only=True)

    if category not in categories:
        flash(f'"{category}" is not a known category.', "warning")
        return redirect(url_for("gallery_home"))

    page = request.args.get("page", 1, type=int)
    per_page = app.config.get("GALLERY_PAGE_SIZE", 24)

    all_products = db.get_all_products(catalog_only=True)
    products = [p for p in all_products if p["Category"] == category]

    total = len(products)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    end = start + per_page
    paged_products = products[start:end]

    for p in paged_products:
        p["image_path"] = find_product_image(p["Product ID"])

    return render_template(
        "gallery_category.html",
        category=category,
        products=paged_products,
        page=page,
        total_pages=total_pages,
        total=total,
        per_page=per_page,
    )


@app.route("/api/prices")
def api_prices():

    # The staff-gated feed preserves its existing field names for authorized
    # Excel Power Query consumers. "id" is used internally by the admin panel.
    return jsonify(db.get_all_products(catalog_only=True))


@app.route("/api/product-images")
def api_product_images():

    # Dedicated endpoint (not folded into /api/prices) so that contract
    # stays exactly as-is for Excel's Power Query integration. Used by
    # precache.js to know which images actually exist on disk without
    # guessing extensions client-side - only products with a real,
    # resolvable file are listed.
    products = db.get_all_products(catalog_only=True)

    images = []
    for p in products:
        image_path = find_product_image(p["Product ID"])
        if image_path:
            images.append({
                "product_id": p["Product ID"],
                "path": image_path,
            })

    return jsonify(images)


# Keep internal Base Price, Actual Base, and B2C history columns out of
# the staff-gated catalog API. The admin Price History tab reads full rows.
_CATALOG_PRICE_HISTORY_FIELDS = (
    "id", "product_id", "product_name",
    "old_retail", "new_retail", "old_wholesale", "new_wholesale",
    "source", "changed_at",
)


def _sanitize_price_history_for_catalog_api(rows):
    return [
        {field: row[field] for field in _CATALOG_PRICE_HISTORY_FIELDS if field in row}
        for row in rows
    ]


def _format_activity_event(event):
    """Format an activity event with human-readable title and message.
    
    Transforms raw activity_log entries into user-friendly notifications
    with clear titles and descriptive messages.
    """
    if not event:
        return event
    
    event_type = event.get("event_type")
    product_name = event.get("product_name") or "Unknown Product"
    product_id = event.get("product_id", "")
    details = event.get("details", "")
    created_at = event.get("created_at", "")
    generation = event.get("generation", 1)
    
    # Generate human-readable title and message based on event type
    if event_type == "product_added":
        # Check if it was from excel upload
        if "excel" in details.lower() or "catalog upload" in details.lower():
            title = f"New product added: {product_name}"
            message = "Added via catalog upload"
        else:
            title = f"New product added: {product_name}"
            message = "Added manually"
    
    elif event_type == "product_replaced":
        # Extract old product name from details if available
        old_name = "previous product"
        if "Replaced" in details and "with" in details:
            try:
                old_name = details.split('Replaced "')[1].split('" with')[0]
            except:
                pass
        title = f"Product replaced: {product_name}"
        message = f"Replaced \"{old_name}\""
    
    elif event_type == "price_changed":
        # Use the existing details which already has formatted price changes
        title = f"Price updated: {product_name}"
        message = details or "Price changed"
    
    elif event_type == "out_of_stock":
        title = f"Out of stock: {product_name}"
        message = "Marked as Out of Stock"
    
    elif event_type == "back_in_stock":
        title = f"Back in stock: {product_name}"
        message = "Now available (In Stock)"
    
    else:
        title = f"Catalog update: {product_name}"
        message = details or "Updated"
    
    # Return enhanced event with formatted fields
    return {
        **event,
        "formatted_title": title,
        "formatted_message": message,
        "display_time": _format_relative_time(created_at),
        "product_link": f"/product/{product_id.replace(' ', '')}" if product_id else None,
    }


def _format_relative_time(sqlite_string):
    """Format SQLite timestamp as relative time (e.g., '2h ago', '3d ago')."""
    if not sqlite_string:
        return "Unknown time"
    
    try:
        # SQLite timestamps are in UTC but without timezone marker
        iso = sqlite_string.replace(" ", "T") + "Z"
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        diff = now - dt
        
        if diff.total_seconds() < 60:
            return "just now"
        elif diff.total_seconds() < 3600:
            mins = int(diff.total_seconds() / 60)
            return f"{mins}m ago"
        elif diff.total_seconds() < 86400:
            hours = int(diff.total_seconds() / 3600)
            return f"{hours}h ago"
        elif diff.total_seconds() < 604800:
            days = int(diff.total_seconds() / 86400)
            return f"{days}d ago"
        else:
            return dt.strftime("%b %d, %Y")
    except Exception:
        return sqlite_string


@app.route("/api/price-history")
def api_price_history():

    # Same idea as /api/prices, so it can be pulled into Excel with Power
    # Query too. The response is allowlisted to keep internal price
    # history fields out of this catalog-facing API.
    # Optional ?product_id=GTM - 0001 filters to a single product;
    # otherwise returns the most recent changes across all products.
    product_id = request.args.get("product_id")

    if product_id:
        rows = db.get_price_history(product_id, limit=1000)
    else:
        rows = db.get_recent_price_changes(limit=1000)

    return jsonify(_sanitize_price_history_for_catalog_api(rows))


@app.route("/api/activity")
def api_activity():

    # Backs the notification bell: new products + price changes, most
    # recent first. "latest_id" is always the true highest id regardless
    # of ?limit, so the client can cheaply check "is there anything new
    # since I last looked" with a small ?limit=1 request instead of
    # pulling the whole feed just to compare one number.
    #
    # ?before_id powers the panel's "See more" button - a cursor, not a
    # page number, so rows already shown can't shift or duplicate if
    # something new gets logged between clicks (see get_recent_activity).
    limit = request.args.get("limit", default=30, type=int)
    limit = max(1, min(limit, 100))
    before_id = request.args.get("before_id", type=int)

    events = db.get_recent_activity(limit=limit, before_id=before_id)

    # Format events with human-readable titles and messages
    formatted_events = [_format_activity_event(e) for e in events]

    # latest_id reflects the true current max regardless of pagination -
    # a "See more" request (before_id set) still needs the real latest_id
    # so the client's unread check stays correct, not the id of the
    # oldest row in this particular page.
    latest_id = db.get_latest_activity_id()

    return jsonify({
        "latest_id": latest_id,
        "events": formatted_events,
        "has_more": len(events) == limit,
    })


@app.route("/api/activity/summary")
def api_activity_summary():
    """Grouped activity summary for the Changes Summary page.
    
    Returns activities grouped by event_type with counts, for a quick
    overview of what changed without scrolling through individual items.
    """
    limit = request.args.get("limit", default=100, type=int)
    limit = max(1, min(limit, 500))
    before_id = request.args.get("before_id", type=int)

    events = db.get_recent_activity(limit=limit, before_id=before_id)
    
    # Group by event_type
    from collections import defaultdict
    groups = defaultdict(list)
    for event in events:
        event_type = event.get("event_type", "unknown")
        formatted = _format_activity_event(event)
        groups[event_type].append(formatted)
    
    # Build summary with counts and sample items per group
    summary = []
    for event_type, items in groups.items():
        # Sort by time descending within each group
        items.sort(key=lambda x: x.get("id", 0), reverse=True)
        
        # Get human-readable group name
        group_names = {
            "product_added": "New Products",
            "product_replaced": "Products Replaced",
            "price_changed": "Price Changes",
            "out_of_stock": "Out of Stock",
            "back_in_stock": "Back in Stock",
        }
        group_name = group_names.get(event_type, event_type.replace("_", " ").title())
        
        summary.append({
            "event_type": event_type,
            "group_name": group_name,
            "count": len(items),
            "items": items[:5],  # Show first 5 items in each group
        })
    
    # Sort groups by most recent activity
    summary.sort(key=lambda g: g["items"][0].get("id", 0) if g["items"] else 0, reverse=True)
    
    latest_id = db.get_latest_activity_id()
    
    return jsonify({
        "latest_id": latest_id,
        "groups": summary,
        "total_count": len(events),
        "has_more": len(events) == limit,
    })


@app.route("/api/push/public-key")
def api_push_public_key():
    # The catalog frontend needs this public key to call PushManager.subscribe().
    return jsonify({"publicKey": VAPID_PUBLIC_KEY})


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    # Browser push subscriptions are available to signed-in catalog users.
    payload = get_json_payload()
    endpoint = payload.get("endpoint")
    keys = payload.get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if not endpoint or not p256dh or not auth:
        return jsonify({"error": "Invalid subscription."}), 400

    user = current_staff_user()
    if user is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        device_name = _push_device_name(payload.get("device_name"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    db.add_push_subscription(
        endpoint,
        p256dh,
        auth,
        user_key=_push_user_key(user),
        user_label=user.get("display_name") or user.get("username"),
        device_name=device_name,
        user_agent=request.user_agent.string,
    )
    return jsonify({"ok": True})


@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    payload = get_json_payload()
    endpoint = payload.get("endpoint")

    user = current_staff_user()
    if user is None:
        return jsonify({"error": "Authentication required."}), 401
    if isinstance(endpoint, str) and endpoint:
        db.remove_push_subscription(endpoint, user_key=_push_user_key(user))

    return jsonify({"ok": True})


@app.route("/api/mobile/login", methods=["POST"])
def api_mobile_login():
    """Authenticate a rep and issue a single-active-device bearer token."""
    payload = get_json_payload()
    raw_username = payload.get("username")
    password = payload.get("password")
    device_name = payload.get("device_name")
    if not isinstance(raw_username, str) or not isinstance(password, str):
        return jsonify({"error": "Username and password are required."}), 400
    if device_name is not None and (
        not isinstance(device_name, str) or len(device_name.strip()) > 40
    ):
        return jsonify({"error": "Device names must be 40 characters or fewer."}), 400
    username = raw_username.strip().lower()
    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    rep = db.get_mobile_rep_by_username(username)
    if (
        rep is None
        or not rep.get("active")
        or not rep.get("mobile_password_hash")
        or not check_password_hash(rep["mobile_password_hash"], password)
    ):
        return jsonify({"error": "Invalid username or password."}), 401

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.set_mobile_token_hash(
        rep["id"],
        token_hash,
        device_name=device_name,
        user_agent=request.user_agent.string,
    )
    return jsonify({
        "access_token": token,
        "rep": {
            "id": rep["id"],
            "code": rep["code"],
            "name": rep["name"],
        },
    })


@app.route("/api/mobile/catalog")
def api_mobile_catalog():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    catalog = db.create_mobile_catalog_snapshot()
    areas = db.get_mobile_area_list()
    catalog["areas"] = areas
    catalog["area_snapshot_id"] = hashlib.sha256(
        json.dumps(areas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return jsonify(catalog)


@app.route("/api/mobile/way-plan")
def api_mobile_way_plan():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    return jsonify({"way_plan": db.get_way_plan_for_rep(rep["id"])})


@app.route("/api/mobile/announcements")
def api_mobile_announcements():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    return jsonify({"announcements": db.get_team_announcements()})


@app.route("/api/mobile/attendance", methods=["GET", "POST"])
def api_mobile_attendance():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    work_date = datetime.now().date().isoformat()
    if request.method == "GET":
        return jsonify({
            "attendance": db.get_rep_attendance_record(rep["id"], work_date),
            "work_date": work_date,
            "holiday": db.get_rep_attendance_holiday(work_date),
            "office_hours": db.get_attendance_settings(),
        })
    try:
        attendance = db.record_rep_attendance(rep["id"], work_date)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "attendance": attendance})


@app.route("/api/mobile/chat", methods=["GET"])
def api_mobile_chat_groups():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    return jsonify({"groups": db.get_mobile_chat_groups(rep["id"])})


@app.route("/api/mobile/chat/<int:group_id>", methods=["GET", "POST"])
def api_mobile_chat_group(group_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    if request.method == "GET":
        after_id = request.args.get("after_id", 0, type=int)
        if after_id < 0:
            return jsonify({"error": "Message cursor must be zero or greater."}), 400
        try:
            messages = db.get_mobile_chat_messages(rep["id"], group_id, after_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 403
        return jsonify({"messages": messages})

    payload = get_json_payload()
    client_message_id = payload.get("client_message_id")
    try:
        parsed_id = uuid.UUID(str(client_message_id))
        if str(parsed_id) != str(client_message_id).lower():
            raise ValueError
    except (ValueError, AttributeError):
        return jsonify({"error": "Message ID must be a UUID."}), 400
    try:
        result = db.add_chat_message(
            group_id,
            payload.get("body", ""),
            rep_id=rep["id"],
            client_message_id=client_message_id,
        )
    except ValueError as exc:
        status = 403 if "member of this chat group" in str(exc) else 400
        return jsonify({"error": str(exc)}), status
    return jsonify({"ok": True, **result})


@app.route("/api/mobile/sync", methods=["POST"])
def api_mobile_sync():
    """Accept an authenticated batch; each client order is independently retry-safe."""
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401

    payload = get_json_payload()
    orders = payload.get("orders")
    if not isinstance(orders, list) or not orders or len(orders) > 50:
        return jsonify({"error": "Provide between 1 and 50 orders."}), 400

    results = []
    for order in orders:
        if not isinstance(order, dict):
            results.append({"ok": False, "error": "Invalid order payload."})
            continue

        client_order_id = order.get("client_order_id")
        try:
            parsed_id = uuid.UUID(str(client_order_id))
            if str(parsed_id) != str(client_order_id).lower():
                raise ValueError
        except (ValueError, AttributeError):
            results.append({
                "client_order_id": client_order_id,
                "ok": False,
                "error": "Order ID must be a UUID.",
            })
            continue

        snapshot_id = order.get("catalog_snapshot_id")
        if not isinstance(snapshot_id, str) or not re.fullmatch(r"[a-f0-9]{64}", snapshot_id):
            results.append({
                "client_order_id": client_order_id,
                "ok": False,
                "error": "Invalid catalog snapshot.",
            })
            continue

        raw_outlet_name = order.get("outlet_name")
        outlet_name = raw_outlet_name.strip() if isinstance(raw_outlet_name, str) else ""
        if not outlet_name or len(outlet_name) > 200:
            results.append({
                "client_order_id": client_order_id,
                "ok": False,
                "error": "Outlet name is required and must be 200 characters or fewer.",
            })
            continue

        raw_outlet_id = order.get("outlet_id")
        outlet_id = None
        if raw_outlet_id is not None:
            if isinstance(raw_outlet_id, bool):
                results.append({
                    "client_order_id": client_order_id,
                    "ok": False,
                    "error": "Invalid outlet selection.",
                })
                continue
            try:
                outlet_id = int(raw_outlet_id)
                if outlet_id < 1:
                    raise ValueError
            except (TypeError, ValueError):
                results.append({
                    "client_order_id": client_order_id,
                    "ok": False,
                    "error": "Invalid outlet selection.",
                })
                continue

        raw_collected_at = order.get("collected_at")
        try:
            if not isinstance(raw_collected_at, str):
                raise ValueError
            collected = datetime.fromisoformat(str(raw_collected_at).replace("Z", "+00:00"))
            if collected.tzinfo is None:
                raise ValueError
            collected_at = collected.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            results.append({
                "client_order_id": client_order_id,
                "ok": False,
                "error": "Order collection time must be an ISO 8601 timestamp with timezone.",
            })
            continue

        try:
            visit_location = _validate_mobile_visit_location(
                order.get("visit_location")
            )
            result = db.create_mobile_order(
                rep_id=rep["id"],
                rep_name=db.rep_label(rep),
                client_order_id=str(parsed_id),
                snapshot_id=snapshot_id,
                outlet_name=outlet_name,
                collected_at=collected_at,
                items=order.get("items"),
                outlet_id=outlet_id,
                visit_location=visit_location,
                invoice_discount=order.get("invoice_discount", 0),
            )
        except ValueError as exc:
            results.append({
                "client_order_id": client_order_id,
                "ok": False,
                "error": str(exc),
            })
            continue

        results.append({
            "client_order_id": str(parsed_id),
            "ok": True,
            **result,
        })

    return jsonify({"results": results})


@app.route("/api/mobile/visits/sync", methods=["POST"])
def api_mobile_visits_sync():
    """Accept an independently retry-safe batch of offline field visits."""
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401

    visits = get_json_payload().get("visits")
    if not isinstance(visits, list) or not visits or len(visits) > 50:
        return jsonify({"error": "Provide between 1 and 50 visits."}), 400

    results = []
    for visit in visits:
        if not isinstance(visit, dict):
            results.append({"ok": False, "error": "Invalid visit payload."})
            continue

        client_visit_id = visit.get("client_visit_id")
        try:
            parsed_id = uuid.UUID(str(client_visit_id))
            if str(parsed_id) != str(client_visit_id).lower():
                raise ValueError
        except (ValueError, AttributeError):
            results.append({
                "client_visit_id": client_visit_id,
                "ok": False,
                "error": "Visit ID must be a UUID.",
            })
            continue

        raw_outlet_name = visit.get("outlet_name")
        outlet_name = raw_outlet_name.strip() if isinstance(raw_outlet_name, str) else ""
        if not outlet_name or len(outlet_name) > 200:
            results.append({
                "client_visit_id": client_visit_id,
                "ok": False,
                "error": "Outlet name is required and must be 200 characters or fewer.",
            })
            continue

        raw_type = visit.get("visit_type", "general")
        visit_type = raw_type.strip() if isinstance(raw_type, str) else ""
        raw_note = visit.get("note", "")
        note = raw_note.strip() if isinstance(raw_note, str) else None
        if not visit_type or len(visit_type) > 40 or note is None or len(note) > 500:
            results.append({
                "client_visit_id": client_visit_id,
                "ok": False,
                "error": "Visit type or note has an invalid value or is too long.",
            })
            continue

        raw_outlet_id = visit.get("outlet_id")
        outlet_id = None
        if raw_outlet_id is not None:
            if isinstance(raw_outlet_id, bool):
                results.append({
                    "client_visit_id": client_visit_id,
                    "ok": False,
                    "error": "Invalid outlet selection.",
                })
                continue
            try:
                outlet_id = int(raw_outlet_id)
                if outlet_id < 1:
                    raise ValueError
            except (TypeError, ValueError):
                results.append({
                    "client_visit_id": client_visit_id,
                    "ok": False,
                    "error": "Invalid outlet selection.",
                })
                continue

        raw_visited_at = visit.get("visited_at")
        try:
            if not isinstance(raw_visited_at, str):
                raise ValueError
            visited = datetime.fromisoformat(raw_visited_at.replace("Z", "+00:00"))
            if visited.tzinfo is None:
                raise ValueError
            visited_at = visited.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            results.append({
                "client_visit_id": client_visit_id,
                "ok": False,
                "error": "Visit time must be an ISO 8601 timestamp with timezone.",
            })
            continue

        try:
            visit_location = _validate_mobile_visit_location(visit.get("visit_location"))
            result = db.create_mobile_visit(
                rep_id=rep["id"],
                rep_name=db.rep_label(rep),
                client_visit_id=str(parsed_id),
                outlet_name=outlet_name,
                visited_at=visited_at,
                visit_type=visit_type,
                note=note,
                outlet_id=outlet_id,
                visit_location=visit_location,
            )
        except ValueError as exc:
            results.append({
                "client_visit_id": client_visit_id,
                "ok": False,
                "error": str(exc),
            })
            continue

        results.append({
            "client_visit_id": str(parsed_id),
            "ok": True,
            **result,
        })

    return jsonify({"results": results})


@app.route("/api/mobile/deliveries")
def api_mobile_deliveries():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    requested_date = request.args.get("date", "").strip()
    try:
        if requested_date:
            datetime.strptime(requested_date, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "Date must use YYYY-MM-DD format."}), 400
    payload = db.get_mobile_deliveries(rep["id"], delivery_date=requested_date or None)
    return jsonify(payload)


@app.route("/api/mobile/orders")
def api_mobile_orders():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    limit = request.args.get("limit", 50, type=int)
    if limit is None or limit < 1:
        return jsonify({"error": "Limit must be a positive integer."}), 400
    return jsonify({"orders": db.get_mobile_orders(rep["id"], limit)})


@app.route("/api/mobile/loadouts", methods=["GET", "POST"])
def api_mobile_loadouts():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401

    if request.method == "GET":
        load_date = request.args.get("date", "").strip()
        if load_date:
            try:
                if date.fromisoformat(load_date).isoformat() != load_date:
                    raise ValueError
            except ValueError:
                return jsonify({"error": "Date must use YYYY-MM-DD format."}), 400
        return jsonify({
            "loadouts": db.get_mobile_loadouts(
                rep_id=rep["id"], load_date=load_date or None
            )
        })

    payload = get_json_payload()
    client_loadout_id = payload.get("client_loadout_id")
    try:
        parsed_id = uuid.UUID(str(client_loadout_id))
        if str(parsed_id) != str(client_loadout_id).lower():
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        return jsonify({"error": "Load-out ID must be a UUID."}), 400
    load_date = payload.get("load_date")
    if not isinstance(load_date, str):
        return jsonify({"error": "Load date must use YYYY-MM-DD format."}), 400
    area = payload.get("area")
    if not isinstance(area, str):
        return jsonify({"error": "Area is required."}), 400
    try:
        if date.fromisoformat(load_date).isoformat() != load_date:
            raise ValueError
        result = db.create_mobile_loadout(
            rep["id"],
            str(parsed_id),
            load_date,
            area,
            payload.get("items"),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, **result}), (
        200 if result["already_exists"] else 201
    )


@app.route("/api/mobile/loadouts/<int:loadout_id>/taken", methods=["POST"])
def api_mobile_loadout_taken(loadout_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        loadout = db.mark_mobile_loadout_taken(loadout_id, rep["id"])
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({
        "ok": True,
        "loadout_id": loadout["id"],
        "status": loadout["status"],
        "taken_at": loadout["taken_at"],
    })


@app.route("/api/mobile/loadouts/<int:loadout_id>", methods=["DELETE"])
def api_mobile_loadout_delete(loadout_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        db.delete_mobile_loadout(loadout_id, rep["id"])
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "loadout_id": loadout_id})


@app.route("/api/mobile/pending-vouchers", methods=["GET", "POST"])
def api_mobile_pending_vouchers():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    if request.method == "GET":
        limit = request.args.get("limit", 100, type=int)
        if limit is None or limit < 1:
            return jsonify({"error": "Limit must be a positive integer."}), 400
        redeliver_date = request.args.get("date", "").strip()
        if redeliver_date:
            try:
                if date.fromisoformat(redeliver_date).isoformat() != redeliver_date:
                    raise ValueError
            except ValueError:
                return jsonify({"error": "Date must use YYYY-MM-DD format."}), 400
        return jsonify({
            "pending_vouchers": db.get_mobile_pending_vouchers(
                rep_id=rep["id"],
                redeliver_date=redeliver_date or None,
                limit=limit,
            )
        })

    payload = get_json_payload()
    raw_outlet_id = payload.get("outlet_id")
    outlet_id = None
    if raw_outlet_id is not None:
        if isinstance(raw_outlet_id, bool):
            return jsonify({"error": "Invalid outlet selection."}), 400
        try:
            outlet_id = int(raw_outlet_id)
            if outlet_id < 1:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid outlet selection."}), 400
    try:
        result = db.create_mobile_pending_voucher(
            rep_id=rep["id"],
            client_voucher_id=payload.get("client_voucher_id"),
            snapshot_id=payload.get("catalog_snapshot_id"),
            outlet_name=payload.get("outlet_name", ""),
            area=payload.get("area", ""),
            redeliver_date=payload.get("redeliver_date"),
            items=payload.get("items"),
            outlet_id=outlet_id,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, **result}), (
        200 if result["already_exists"] else 201
    )


@app.route("/api/mobile/pending-orders")
def api_mobile_pending_orders():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    limit = request.args.get("limit", 100, type=int)
    if limit is None or limit < 1:
        return jsonify({"error": "Limit must be a positive integer."}), 400
    return jsonify({
        "mobile_orders": db.get_mobile_pending_orders(
            rep_id=rep["id"], limit=limit
        )
    })


@app.route(
    "/api/mobile/pending-orders/<int:mobile_order_id>/close",
    methods=["POST"],
)
def api_mobile_pending_order_close(mobile_order_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        order = db.close_mobile_pending_order(mobile_order_id, rep["id"])
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({
        "ok": True,
        "mobile_order_id": order["id"],
        "status": order["status"],
    })


@app.route(
    "/api/mobile/pending-vouchers/<int:pending_voucher_id>/cancel",
    methods=["POST"],
)
def api_mobile_pending_voucher_cancel(pending_voucher_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        voucher = db.cancel_mobile_pending_voucher(
            pending_voucher_id, rep["id"]
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    if voucher["status"] != "cancelled":
        return jsonify({
            "error": "Only a pending voucher can be cancelled.",
            "status": voucher["status"],
        }), 409
    return jsonify({
        "ok": True,
        "pending_voucher_id": voucher["id"],
        "status": voucher["status"],
    })


@app.route(
    "/api/mobile/pending-vouchers/<int:pending_voucher_id>/convert",
    methods=["POST"],
)
def api_mobile_pending_voucher_convert(pending_voucher_id):
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    try:
        voucher = db.claim_mobile_pending_voucher(
            pending_voucher_id, rep["id"]
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    if voucher["status"] == "converted":
        return jsonify({
            "ok": True,
            "pending_voucher_id": pending_voucher_id,
            "order_id": voucher["order_id"],
            "already_converted": True,
        })
    if voucher["status"] != "converting":
        return jsonify({
            "error": "Only a pending voucher can be converted.",
            "status": voucher["status"],
        }), 409

    try:
        result = db.create_mobile_order(
            rep_id=rep["id"],
            rep_name=db.rep_label(rep),
            client_order_id=f"pending-voucher-{pending_voucher_id}",
            snapshot_id=voucher["catalog_snapshot_id"],
            outlet_name=voucher["outlet_name"],
            collected_at=datetime.now(timezone.utc).isoformat(),
            items=[
                {
                    "product_pk": item["product_pk"],
                    "quantity": item["quantity"],
                    "tier": item["tier"],
                }
                for item in voucher["items"]
            ],
            outlet_id=voucher["outlet_id"],
        )
        db.finalize_mobile_pending_voucher(
            pending_voucher_id, rep["id"], result["order_id"]
        )
    except ValueError as exc:
        db.release_mobile_pending_voucher(pending_voucher_id, rep["id"])
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "ok": True,
        "pending_voucher_id": pending_voucher_id,
        "order_id": result["order_id"],
        "already_converted": result["already_synced"],
    })


@app.route("/api/mobile/deliveries/sync", methods=["POST"])
def api_mobile_deliveries_sync():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    attempts = get_json_payload().get("attempts")
    if not isinstance(attempts, list) or not attempts or len(attempts) > 50:
        return jsonify({"error": "Provide between 1 and 50 delivery attempts."}), 400

    results = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            results.append({"ok": False, "error": "Invalid delivery attempt."})
            continue
        client_attempt_id = attempt.get("client_attempt_id")
        try:
            parsed_id = uuid.UUID(str(client_attempt_id))
            if str(parsed_id) != str(client_attempt_id).lower():
                raise ValueError
        except (ValueError, AttributeError):
            results.append({
                "client_attempt_id": client_attempt_id,
                "ok": False,
                "error": "Delivery attempt ID must be a UUID.",
            })
            continue

        raw_order_id = attempt.get("order_id")
        if isinstance(raw_order_id, bool) or (
            isinstance(raw_order_id, float) and not raw_order_id.is_integer()
        ):
            results.append({
                "client_attempt_id": client_attempt_id,
                "ok": False,
                "error": "Invalid order selection.",
            })
            continue
        try:
            order_id = int(raw_order_id)
            if order_id < 1:
                raise ValueError
        except (TypeError, ValueError):
            results.append({
                "client_attempt_id": client_attempt_id,
                "ok": False,
                "error": "Invalid order selection.",
            })
            continue

        outcome = attempt.get("result")
        if not isinstance(outcome, str) or outcome not in {"delivered", "failed"}:
            results.append({
                "client_attempt_id": client_attempt_id,
                "ok": False,
                "error": "Choose delivered or failed.",
            })
            continue
        try:
            location = _validate_mobile_visit_location(attempt.get("visit_location"))
            result = db.record_mobile_delivery_attempt(
                rep_id=rep["id"],
                client_attempt_id=str(parsed_id),
                order_id=order_id,
                result=outcome,
                failure_reason=attempt.get("failure_reason", ""),
                note=attempt.get("note", ""),
                cash_collected=attempt.get("cash_collected", 0),
                visit_location=location,
                delivered_items=attempt.get("delivered_items"),
            )
        except ValueError as exc:
            results.append({
                "client_attempt_id": client_attempt_id,
                "ok": False,
                "error": str(exc),
            })
            continue
        results.append({
            "client_attempt_id": str(parsed_id),
            "ok": True,
            **result,
        })
    return jsonify({"results": results})


@app.route("/api/mobile/handovers/sync", methods=["POST"])
def api_mobile_handovers_sync():
    rep = get_mobile_rep()
    if rep is None:
        return jsonify({"error": "Authentication required."}), 401
    handovers = get_json_payload().get("handovers")
    if not isinstance(handovers, list) or not handovers or len(handovers) > 20:
        return jsonify({"error": "Provide between 1 and 20 handovers."}), 400

    results = []
    for handover in handovers:
        if not isinstance(handover, dict):
            results.append({"ok": False, "error": "Invalid handover record."})
            continue
        handover_id = handover.get("client_handover_id")
        try:
            parsed_id = uuid.UUID(str(handover_id))
            if str(parsed_id) != str(handover_id).lower():
                raise ValueError
        except (ValueError, AttributeError):
            results.append({
                "client_handover_id": handover_id,
                "ok": False,
                "error": "Handover ID must be a UUID.",
            })
            continue

        handover_date = handover.get("handover_date")
        try:
            if not isinstance(handover_date, str):
                raise ValueError
            datetime.strptime(handover_date, "%Y-%m-%d")
        except ValueError:
            results.append({
                "client_handover_id": handover_id,
                "ok": False,
                "error": "Handover date must use YYYY-MM-DD format.",
            })
            continue
        try:
            result = db.create_mobile_delivery_handover(
                rep_id=rep["id"],
                client_handover_id=str(parsed_id),
                attempt_ids=handover.get("attempt_ids"),
                declared_cash=handover.get("declared_cash"),
                handover_date=handover_date,
                note=handover.get("note", ""),
            )
        except ValueError as exc:
            results.append({
                "client_handover_id": handover_id,
                "ok": False,
                "error": str(exc),
            })
            continue
        results.append({
            "client_handover_id": str(parsed_id),
            "ok": True,
            **result,
        })
    return jsonify({"results": results})


@app.route("/order/submit", methods=["POST"])
def order_submit():

    # Staff sessions are required for browser orders; mobile orders use the
    # separate bearer-authenticated endpoints above.
    payload = get_json_payload()

    rep_name = (payload.get("rep_name") or "").strip()
    outlet_name = (payload.get("outlet_name") or "").strip()
    cart_items = payload.get("items") or []
    idempotency_key = (payload.get("idempotency_key") or "").strip() or None

    if not rep_name:
        return jsonify({"error": "Please select a sales rep."}), 400

    if not outlet_name:
        return jsonify({"error": "Outlet name is required."}), 400

    if not isinstance(cart_items, list) or not cart_items:
        return jsonify({"error": "Order is empty."}), 400

    # SECURITY: rep_name must exactly match one of the currently active,
    # admin-managed reps - never trust a rep string typed/tampered by the
    # client, since the whole point of this feature is "reps pick from a
    # list, they can't type anything."
    valid_labels = {db.rep_label(r) for r in db.get_active_reps()}
    if rep_name not in valid_labels:
        return jsonify({"error": "Invalid sales rep selected."}), 400

    try:
        order_id, total_retail, total_wholesale = db.create_order(
            rep_name,
            cart_items,
            outlet_name=outlet_name,
            idempotency_key=idempotency_key,
            invoice_discount=payload.get("invoice_discount", 0),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if order_id is None:
        return jsonify({"error": "No valid items in this order."}), 400
    order, _items = db.get_order(order_id)

    return jsonify({
        "order_id": order_id,
        "total_retail": total_retail,
        "total_wholesale": total_wholesale,
        "total_due": order["total_due"],
    })


@app.route("/sw.js")
def sw():

    response = send_from_directory(
        "static",
        "sw.js",
        mimetype="application/javascript"
    )

    response.headers["Service-Worker-Allowed"] = "/"

    return response


# ------------------------
# Login
# ------------------------

@app.route("/setup", methods=["GET", "POST"])
def first_run_setup():
    if login_required():
        return redirect(url_for("admin"))
    if os.environ.get("GTM_ENABLE_FIRST_RUN_SETUP") != "1":
        return redirect(url_for("login"))
    if db.get_staff_users():
        return redirect(url_for("login"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        display_name = request.form.get("display_name", "").strip()
        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
        else:
            try:
                db.create_first_owner(
                    username,
                    display_name,
                    generate_password_hash(password),
                )
            except ValueError as exc:
                flash(str(exc), "danger")
            except sqlite3.IntegrityError:
                flash("That username is already in use.", "danger")
            else:
                flash("Owner account created. Sign in to continue.", "success")
                return redirect(url_for("login"))

    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():

    if current_staff_user():
        user = current_staff_user()
        return redirect(
            _safe_local_next(request.args.get("next"))
            or _default_staff_destination(user)
        )

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        remote_addr = request.remote_addr or ""
        locked = db.is_staff_login_locked(username, remote_addr)
        candidate = None
        if not locked and username.casefold() != ADMIN_USERNAME.casefold():
            candidate = db.get_staff_user_by_username(username)
        if locked:
            password_hash = DUMMY_PASSWORD_HASH
        elif username == ADMIN_USERNAME:
            password_hash = ADMIN_PASSWORD_HASH
        elif candidate:
            password_hash = candidate["password_hash"]
        else:
            password_hash = DUMMY_PASSWORD_HASH
        password_matches = check_password_hash(password_hash, password)
        is_legacy_admin = (
            not locked and username == ADMIN_USERNAME and password_matches
        )
        staff_user = (
            candidate
            if not locked
            and username.casefold() != ADMIN_USERNAME.casefold()
            and candidate
            and password_matches
            else None
        )
        if not is_legacy_admin and staff_user is None:
            if not locked:
                db.record_staff_login_failure(username, remote_addr)
            flash("Invalid username or password.", "danger")
            return redirect(url_for("login"))

        db.clear_staff_login_failures(username, remote_addr)
        session.clear()
        session["admin"] = True
        session["admin_username"] = (
            staff_user["username"] if staff_user else ADMIN_USERNAME
        )
        if staff_user:
            session["staff_user_id"] = staff_user["id"]
        session.permanent = True
        flash("Welcome back!", "success")

        user = current_staff_user()
        next_url = _safe_local_next(request.form.get("next", ""))
        return redirect(next_url or _default_staff_destination(user))

    return render_template("login.html", next_url=request.args.get("next", ""))


@app.route("/logout")
def logout():
    token = session.get("staff_session_token")
    if token:
        db.revoke_staff_session_token(
            hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        )
    session.clear()

    flash("Logged out.", "success")

    response = app.make_response(render_template("logout.html"))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


@app.route("/access-denied")
def access_denied():
    return render_template("access_denied.html"), 403


@app.route("/language/<code>")
def set_language(code):
    if code not in UI_LANGUAGES:
        code = "en"

    destination = request.args.get("next", "")
    parsed_destination = urlsplit(destination)
    if (
        not parsed_destination.path.startswith("/")
        or parsed_destination.path.startswith("//")
        or parsed_destination.scheme
        or parsed_destination.netloc
        or "\\" in parsed_destination.path
        or any(ord(char) < 32 for char in destination)
    ):
        destination = url_for("home")
    else:
        destination = parsed_destination.path
        if parsed_destination.query:
            destination += f"?{parsed_destination.query}"
        if parsed_destination.fragment:
            destination += f"#{parsed_destination.fragment}"

    response = redirect(destination)
    response.set_cookie(
        "gtm_lang",
        code,
        max_age=365 * 24 * 60 * 60,
        secure=request.is_secure,
        httponly=True,
        samesite="Lax",
    )
    return response


STAFF_PERMISSION_OPTIONS = (
    ("dashboard.view", "Dashboard"),
    ("catalog.view", "Private catalog and prices"),
    ("products.manage", "Products and product images"),
    ("orders.manage", "Sales orders and invoices"),
    ("deliveries.manage", "Delivery assignments and cash handovers"),
    ("returns.manage", "Customer returns and damage"),
    ("outlets.manage", "Outlets"),
    ("sales_report.view", "Sales reports"),
    ("finance.manage", "Finance and expenses"),
    ("communications.manage", "Announcements and team chat"),
    ("attendance.view", "Attendance"),
    ("backup.manage", "Database backup"),
    ("inventory.manage", "Inventory ledger"),
    ("stock_counts.manage", "Stock counts"),
    ("purchases.manage", "Supplier purchases and receiving"),
    ("settlements.manage", "Supplier settlements"),
    ("catalog_import.manage", "Catalog upload and audit"),
    ("team.manage", "Sales representative management"),
    ("user_management.manage", "Staff accounts"),
    ("role_management.manage", "Roles and permissions"),
    ("leader_prices.view", "Leader prices and margins (Base Price only)"),
    ("leader_prices.toggle", "Enable or disable leader-price access"),
    ("areas.manage", "Manage sales-area directory"),
    ("business.manage", "Business profile and print letterhead"),
)


@app.route("/admin/users")
def admin_users():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    return render_template(
        "admin_users.html",
        staff_users=db.get_staff_users(),
        roles=db.get_staff_roles(),
        departments=db.get_departments(),
        stock_locations=db.get_stock_locations(),
        can_manage_location_scopes=_can_manage_owner_accounts(
            current_staff_user()
        ),
    )


@app.route("/admin/users/add", methods=["POST"])
def admin_user_add():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    username = request.form.get("username", "").strip()
    if username.casefold() == ADMIN_USERNAME.casefold():
        flash("That username is reserved for the configured owner account.", "danger")
        return redirect(url_for("admin_users"))
    current_user = current_staff_user()
    privileged_role_ids = {
        str(role_id)
        for role_id in (_owner_role_id(), _finance_role_id())
        if role_id is not None
    }
    if (
        str(request.form.get("role_id", "")) in privileged_role_ids
        and not _can_manage_owner_accounts(current_user)
    ):
        flash("Only an owner can assign the Owner or Finance role.", "danger")
        return redirect(url_for("admin_users"))
    password = request.form.get("password", "")
    if len(password) < 8:
        flash("Staff passwords must contain at least 8 characters.", "danger")
        return redirect(url_for("admin_users"))
    try:
        db.create_staff_user(
            username,
            request.form.get("display_name", ""),
            generate_password_hash(password),
            request.form.get("role_id", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            team=request.form.get("team", ""),
            department_id=request.form.get("department_id", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Staff account created.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:staff_user_id>/edit", methods=["POST"])
def admin_user_edit(staff_user_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    active_value = request.form.get("active")
    if active_value not in {"0", "1"}:
        flash("Choose a valid account status.", "danger")
        return redirect(url_for("admin_users"))
    active = active_value == "1"
    role_id = request.form.get("role_id", "")
    current_user = current_staff_user()
    privileged_role_ids = {
        str(privileged_id)
        for privileged_id in (_owner_role_id(), _finance_role_id())
        if privileged_id is not None
    }
    if (
        str(role_id) in privileged_role_ids
        and not _can_manage_owner_accounts(current_user)
    ):
        flash("Only an owner can assign the Owner or Finance role.", "danger")
        return redirect(url_for("admin_users"))
    if session.get("staff_user_id") == staff_user_id:
        current_user = db.get_staff_user(staff_user_id)
        if (
            not active
            or not current_user
            or str(current_user["role_id"]) != str(role_id)
        ):
            flash("You cannot deactivate or change the role of your own account.", "danger")
            return redirect(url_for("admin_users"))
    else:
        target_user = db.get_staff_user(staff_user_id)
        if (
            target_user
            and target_user["role_name"] in {"owner", "finance"}
            and current_user["role_name"] != "owner"
            and not current_user["is_legacy_admin"]
        ):
            flash("Only an owner can change an Owner or Finance account.", "danger")
            return redirect(url_for("admin_users"))

    password = request.form.get("password", "")
    if password and len(password) < 8:
        flash("Staff passwords must contain at least 8 characters.", "danger")
        return redirect(url_for("admin_users"))
    password_hash = generate_password_hash(password) if password else None
    manages_location_scopes = _can_manage_owner_accounts(current_user)
    selected_location_ids = request.form.getlist("stock_location_ids")
    home_location_id = None
    if manages_location_scopes:
        valid_location_ids = {row["id"] for row in db.get_stock_locations()}
        try:
            parsed_location_ids = {int(value) for value in selected_location_ids}
            raw_home_location_id = request.form.get("home_stock_location_id", "")
            home_location_id = (
                int(raw_home_location_id) if raw_home_location_id else None
            )
        except (TypeError, ValueError):
            flash("Choose valid stock locations.", "danger")
            return redirect(url_for("admin_users"))
        if not parsed_location_ids.issubset(valid_location_ids):
            flash("Choose valid stock locations.", "danger")
            return redirect(url_for("admin_users"))
        if home_location_id is not None and home_location_id not in parsed_location_ids:
            flash("Home location must be included in the assigned stock locations.", "danger")
            return redirect(url_for("admin_users"))
    try:
        db.update_staff_user(
            staff_user_id,
            request.form.get("display_name", ""),
            role_id,
            active,
            password_hash=password_hash,
            team=request.form.get("team", ""),
            department_id=request.form.get("department_id", ""),
        )
        if manages_location_scopes:
            db.set_staff_user_stock_locations(
                staff_user_id, parsed_location_ids
            )
            if home_location_id is not None:
                db.set_staff_user_home_stock_location(
                    staff_user_id, home_location_id
                )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Staff account updated.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/departments", methods=["GET", "POST"])
def admin_departments():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        try:
            db.create_department(
                request.form.get("name", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Department created.", "success")
        return redirect(url_for("admin_departments"))
    return render_template("admin_departments.html", departments=db.get_departments())


@app.route("/admin/departments/<int:department_id>/delete", methods=["POST"])
def admin_department_delete(department_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.delete_department(department_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Department deleted; staff were left unassigned.", "success")
    return redirect(url_for("admin_departments"))


@app.route("/admin/roles")
def admin_roles():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    return render_template(
        "admin_roles.html",
        roles=db.get_staff_roles(),
        permission_options=STAFF_PERMISSION_OPTIONS,
    )


@app.route("/admin/roles/add", methods=["POST"])
def admin_role_add():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.create_staff_role(
            request.form.get("name", ""),
            request.form.get("label", ""),
            request.form.getlist("permissions"),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Role created.", "success")
    return redirect(url_for("admin_roles"))


@app.route("/admin/roles/<int:role_id>/edit", methods=["POST"])
def admin_role_edit(role_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.update_staff_role(
            role_id,
            request.form.get("label", ""),
            request.form.getlist("permissions"),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Role permissions updated.", "success")
    return redirect(url_for("admin_roles"))


@app.route("/admin/roles/<int:role_id>/delete", methods=["POST"])
def admin_role_delete(role_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.delete_staff_role(role_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Role deleted.", "success")
    return redirect(url_for("admin_roles"))


# ------------------------
# Admin Dashboard
# ------------------------

@app.route("/admin")
def admin():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    can_manage_products = has_staff_permission("products.manage")
    can_view_orders = has_staff_permission("orders.manage")
    stats = db.get_stats() if can_manage_products else {
        "products": 0,
        "categories": 0,
        "instock": 0,
        "outofstock": 0,
    }
    today = datetime.now().date().isoformat()
    today_orders = (
        db.get_order_summary(today)
        if can_view_orders
        else {"order_count": 0, "total_retail": 0, "outlet_count": 0}
    )
    recent_orders = db.get_all_orders()[:5] if can_view_orders else []

    last_updated = None

    if os.path.exists(EXCEL_FILE):
        last_updated = os.path.getmtime(EXCEL_FILE)

    return render_template(
        "admin.html",
        stats=stats,
        today=today,
        today_orders=today_orders,
        recent_orders=recent_orders,
        last_updated=last_updated,
        filename=os.path.basename(EXCEL_FILE)
    )


@app.route("/admin/upload-images", methods=["GET", "POST"])
def admin_upload_images():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if request.method == "GET":
        return render_template("admin_upload_images.html")

    zip_file = request.files.get("zip_file")
    if not zip_file or not zip_file.filename:
        flash("No ZIP file selected.", "danger")
        return render_template("admin_upload_images.html")

    if not zip_file.filename.lower().endswith(".zip"):
        flash("Only .zip files are accepted.", "danger")
        return render_template("admin_upload_images.html")

    results = []
    success = 0
    skipped = 0
    errors = 0

    try:
        import zipfile as zipfile_module
        with zipfile_module.ZipFile(zip_file) as archive:
            for entry in archive.namelist():
                base = os.path.basename(entry)
                if not base or base.startswith("."):
                    continue

                ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
                if ext not in app.config["ALLOWED_IMAGE_EXTENSIONS"]:
                    results.append((base, "skip", "Not an image file — skipped."))
                    skipped += 1
                    continue

                name_without_ext = base.rsplit(".", 1)[0].upper()
                if not name_without_ext.startswith("GTM-"):
                    results.append((base, "error", "Filename must start with 'GTM-' (example: GTM-0001.jpg)."))
                    errors += 1
                    continue

                product_id = name_without_ext
                product = db.get_product_by_business_id(product_id)
                if product is None:
                    results.append((base, "error", f"No product found with ID '{product_id}'."))
                    errors += 1
                    continue

                try:
                    raw_bytes = archive.read(entry)
                except Exception as exc:
                    results.append((base, "error", f"Could not read ZIP entry: {exc}"))
                    errors += 1
                    continue

                if len(raw_bytes) > app.config["MAX_IMAGE_SIZE"]:
                    mb = len(raw_bytes) / 1024 / 1024
                    max_mb = app.config["MAX_IMAGE_SIZE"] / 1024 / 1024
                    results.append((base, "error", f"Too large ({mb:.1f} MB, max {max_mb:.0f} MB)."))
                    errors += 1
                    continue

                try:
                    compressed = compress_to_webp(BytesIO(raw_bytes))
                except Exception as exc:
                    results.append((base, "error", f"Image processing failed: {exc}"))
                    errors += 1
                    continue

                target_name = f"{product_id}.webp"
                target_path = os.path.join(app.config["PRODUCT_IMAGES_DIR"], target_name)
                try:
                    with open(target_path, "wb") as fh:
                        fh.write(compressed.getvalue())
                    thumb_path = os.path.join(app.config["THUMBNAILS_DIR"], f"{product_id}.webp")
                    if os.path.exists(thumb_path):
                        os.remove(thumb_path)
                    db.update_product(product["id"], {**product, "has_image": True})
                    results.append((base, "ok", f"Saved as {target_name}."))
                    success += 1
                except Exception as exc:
                    results.append((base, "error", f"Could not save file: {exc}"))
                    errors += 1
    except Exception as exc:
        flash(f"Invalid or corrupted ZIP file: {exc}", "danger")
        return render_template("admin_upload_images.html")

    return render_template(
        "admin_upload_images.html",
        results=results,
        success=success,
        skipped=skipped,
        errors=errors,
    )


@app.route("/admin/clear-thumbnail-cache", methods=["POST"])
def admin_clear_thumbnail_cache():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    deleted = 0
    for filename in os.listdir(app.config["THUMBNAILS_DIR"]):
        if filename.endswith(".webp"):
            try:
                os.remove(os.path.join(app.config["THUMBNAILS_DIR"], filename))
                deleted += 1
            except OSError:
                pass

    flash(f"Cleared {deleted} cached thumbnails.", "success")
    return redirect(url_for("admin"))


# ------------------------
# Manage Products (Edit / Add / Delete)
# ------------------------

@app.route("/admin/products")
def admin_products():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    products = db.get_all_products(include_internal=True)
    categories = db.get_categories()
    supplier_states = db.get_supplier_states()

    return render_template(
        "admin_products.html",
        products=products,
        categories=categories,
        supplier_states=supplier_states,
    )


@app.route("/admin/images")
def admin_images():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    products = db.get_all_products()
    for product in products:
        product["image_path"] = find_product_image(product["Product ID"])
        product["has_image"] = bool(product["image_path"])

    return render_template(
        "admin_images.html",
        products=products,
    )


@app.route("/admin/products/add", methods=["GET", "POST"])
def admin_product_add():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    categories = db.get_categories()
    available_ids = db.get_available_product_ids()

    if request.method == "POST":

        data = product_form_to_dict(request.form)

        form_errors = validate_product_form(data)

        if form_errors:
            for err in form_errors:
                flash(err, "danger")
            return render_template(
                "product_form.html",
                product=None,
                mode="add",
                form_data=data,
                next_product_id=db.peek_next_product_id(),
                available_ids=available_ids,
                categories=categories
            )

        reuse_id = request.form.get("reuse_product_id", "").strip()

        if reuse_id:
            # Reusing an existing Out Of Stock product's ID
            try:
                before_id = db.get_latest_activity_id()
                product_pk = db.reuse_product_id(reuse_id, data)
                notify_activity_since(before_id)
                _notify_messenger_catalog_change(
                    "new",
                    data["product_name"],
                    data.get("retail", 0),
                    data.get("wholesale", 0),
                )

                # Handle image upload for reused product
                uploaded_image = request.files.get("product_image")
                if uploaded_image and uploaded_image.filename:
                    try:
                        expected_filename = save_product_image(uploaded_image, reuse_id)
                        # Update has_image flag
                        conn = db.get_db_connection()
                        conn.execute(
                            "UPDATE products SET has_image = 1 WHERE product_id = ?",
                            (reuse_id,)
                        )
                        conn.commit()
                        conn.close()
                        flash(f"Image saved as {expected_filename}.", "success")
                    except Exception as exc:
                        flash(f"Image upload failed: {exc}", "danger")

                flash(f"Replaced product with \"{data['product_name']}\" using {reuse_id}.", "success")
            except ValueError as e:
                flash(str(e), "danger")
                return render_template(
                    "product_form.html",
                    product=None,
                    mode="add",
                    form_data=data,
                    next_product_id=db.peek_next_product_id(),
                    available_ids=available_ids,
                    categories=categories
                )
        else:
            # Normal new product - generate new ID
            next_id = db.get_next_product_id()
            data["product_id"] = next_id

            uploaded_image = request.files.get("product_image")
            if uploaded_image and uploaded_image.filename:
                try:
                    _, expected_filename = prepare_uploaded_product_image(uploaded_image, next_id)
                    save_product_image(uploaded_image, next_id)
                    data["has_image"] = True
                    flash(f"Image saved as {expected_filename}.", "success")
                except Exception as exc:
                    flash(f"Image upload failed: {exc}", "danger")
                    return render_template(
                        "product_form.html",
                        product=None,
                        mode="add",
                        form_data=data,
                        next_product_id=next_id,
                        available_ids=available_ids,
                        categories=categories
                    )

            before_id = db.get_latest_activity_id()
            db.add_product(data)
            notify_activity_since(before_id)
            _notify_messenger_catalog_change(
                "new",
                data["product_name"],
                data.get("retail", 0),
                data.get("wholesale", 0),
            )

            flash(f"Added \"{data['product_name']}\" as {next_id}.", "success")

        return redirect(url_for("admin_products"))

    # GET (just showing the form): PEEK only, don't reserve/consume a
    # real id - this is a preview, not a commitment. The actual id is
    # generated fresh at submit time above (line ~536), which is also
    # why it's safe for this preview number to differ from what a
    # concurrent admin's submit ends up using.
    next_id = db.peek_next_product_id()

    return render_template(
        "product_form.html",
        product=None,
        mode="add",
        form_data=None,
        next_product_id=next_id,
        available_ids=available_ids,
        categories=categories
    )


@app.route("/admin/products/<int:product_id>/edit", methods=["GET", "POST"])
def admin_product_edit(product_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    product = db.get_product(product_id, include_internal=True)

    if product is None:
        flash("Product not found.", "danger")
        return redirect(url_for("admin_products"))

    categories = db.get_categories()
    pack_info = db.get_product_pack_info(product_id)

    if request.method == "POST":

        data = product_form_to_dict(request.form)

        form_errors = validate_product_form(data)

        if form_errors:
            for err in form_errors:
                flash(err, "danger")
            return render_template(
                "product_form.html",
                product=product,
                mode="edit",
                form_data=data,
                categories=categories,
                pack_info=pack_info,
                price_history=db.get_price_history(product["Product ID"])
            )

        uploaded_image = request.files.get("product_image")
        if uploaded_image and uploaded_image.filename:
            if product.get("has_image") and not request.form.get("confirm_replace_image"):
                flash("This product already has an image. Check the replacement box to confirm replacing it.", "warning")
                return render_template(
                    "product_form.html",
                    product=product,
                    mode="edit",
                    form_data=data,
                    categories=categories,
                    pack_info=pack_info,
                    price_history=db.get_price_history(product["Product ID"]),
                    show_replace_warning=True,
                )

            try:
                current_product_id = data.get("product_id") or product["Product ID"]
                if product.get("has_image") and current_product_id != product["Product ID"]:
                    delete_product_image_files(product["Product ID"])
                saved_name = save_image_upload(uploaded_image, current_product_id)
                data["has_image"] = True
                flash(f"Image saved as {saved_name}.", "success")
            except Exception as exc:
                flash(f"Image upload failed: {exc}", "danger")
                return render_template(
                    "product_form.html",
                    product=product,
                    mode="edit",
                    form_data=data,
                    categories=categories,
                    pack_info=pack_info,
                    price_history=db.get_price_history(product["Product ID"])
                )

        if request.form.get("delete_image"):
            delete_product_image_files(product["Product ID"])
            data["has_image"] = False
            flash("Image deleted.", "success")

        before_id = db.get_latest_activity_id()
        db.update_product(product_id, data)
        notify_activity_since(before_id)
        if (
            float(data.get("retail") or 0) != float(product.get("Retail") or 0)
            or float(data.get("wholesale") or 0)
            != float(product.get("Wholesale") or 0)
        ):
            _notify_messenger_catalog_change(
                "price",
                data["product_name"],
                data.get("retail", 0),
                data.get("wholesale", 0),
            )

        flash(f"Updated \"{data['product_name']}\".", "success")

        return redirect(url_for("admin_products"))

    price_history = db.get_price_history(product["Product ID"])

    return render_template(
        "product_form.html",
        product=product,
        mode="edit",
        form_data=None,
        categories=categories,
        price_history=price_history,
        pack_info=pack_info,
    )


@app.route("/admin/products/<int:product_id>/pack-link", methods=["POST"])
def admin_product_pack_link(product_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        base_product_pk = int(request.form.get("base_product_pk", ""))
        db.set_product_pack_link(
            product_id,
            base_product_pk,
            request.form.get("pack_factor", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Enter a valid pack relationship.", "danger")
    else:
        flash("Pack linked. Inventory is now shared in the base product's units.", "success")
    return redirect(url_for("admin_product_edit", product_id=product_id))


@app.route("/admin/products/<int:product_id>/pack-unlink", methods=["POST"])
def admin_product_pack_unlink(product_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.unlink_product_pack(
            product_id,
            request.form.get("packs", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Enter a valid whole-pack quantity.", "danger")
    else:
        flash("Pack unlinked. The selected full packs are now separate stock.", "success")
    return redirect(url_for("admin_product_edit", product_id=product_id))


@app.route("/admin/products/<int:product_id>/images", methods=["GET", "POST"])
def admin_product_images(product_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    product = db.get_product(product_id)
    if product is None:
        flash("Product not found.", "danger")
        return redirect(url_for("admin_products"))

    if request.method == "POST":
        payload = product_record_to_db_payload(product)

        if request.form.get("delete_image"):
            delete_product_image_files(product["Product ID"])
            payload["has_image"] = False
            db.update_product(product_id, payload)
            flash("Image deleted.", "success")
            return redirect(url_for("admin_product_images", product_id=product_id))

        uploaded_image = request.files.get("product_image")
        if uploaded_image and uploaded_image.filename:
            if product.get("has_image") and not request.form.get("confirm_replace_image"):
                flash("This product already has an image. Check the replacement box to confirm replacing it.", "warning")
                return render_template("product_image_form.html", product=product, replace_warning=True)

            try:
                saved_name = save_image_upload(uploaded_image, product["Product ID"])
                payload["has_image"] = True
                db.update_product(product_id, payload)
                flash(f"Image updated for {product['Product ID']} as {saved_name}.", "success")
                return redirect(url_for("admin_product_images", product_id=product_id))
            except Exception as exc:
                flash(f"Image upload failed: {exc}", "danger")
                return render_template("product_image_form.html", product=product)

        flash("No image file was selected.", "warning")

    return render_template("product_image_form.html", product=product)


@app.route("/admin/products/<int:product_id>/sellable", methods=["POST"])
def admin_product_sellable(product_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    wanted_state = request.form.get("want")
    if wanted_state not in ("0", "1"):
        abort(400)
    product = db.get_product(product_id)
    if not product:
        abort(404)
    if not db.set_product_sellable(product_id, wanted_state == "1"):
        abort(404)
    _notify_messenger_catalog_change(
        "reopened" if wanted_state == "1" else "closed",
        product["Product Name"],
    )

    flash(
        "Sales enabled for this product."
        if wanted_state == "1"
        else "Sales disabled for this product.",
        "success",
    )
    return redirect(url_for("admin_products"))


@app.route("/admin/suppliers/toggle", methods=["POST"])
def admin_supplier_toggle():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    supplier = request.form.get("supplier", "").strip()
    wanted_state = request.form.get("want")
    if not supplier or wanted_state not in ("0", "1"):
        abort(400)
    if not db.set_supplier_closed(supplier, wanted_state == "1"):
        abort(404)

    flash(
        f"Sales reopened for supplier {supplier}."
        if wanted_state == "0"
        else f"Sales closed for supplier {supplier}. Its products are hidden from the public catalog.",
        "success",
    )
    return redirect(url_for("admin_products"))


@app.route("/admin/products/<int:product_id>/delete", methods=["POST"])
def admin_product_delete(product_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    product = db.get_product(product_id)

    try:
        db.delete_product(product_id)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_products"))

    name = product["Product Name"] if product else "Product"

    flash(f"Deleted \"{name}\".", "success")

    return redirect(url_for("admin_products"))


@app.route("/admin/reps")
def admin_reps():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    reps = db.get_all_reps()

    return render_template("admin_reps.html", reps=reps)


@app.route("/admin/ways", methods=["GET", "POST"])
def admin_ways():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if request.method == "POST":
        areas = {}
        fuels = {}
        rotations = {}
        for key, value in request.form.items():
            for kind, target in (
                ("area", areas),
                ("fuel", fuels),
                ("rotation", rotations),
            ):
                prefix = f"{kind}:"
                if key.startswith(prefix):
                    try:
                        first, second = key[len(prefix):].rsplit(":", 1)
                    except ValueError:
                        flash("Invalid Way Plan field.", "danger")
                        return redirect(url_for("admin_ways"))
                    target[(first, second)] = value
                    break
        teams = [
            team.strip()
            for team in request.form.get("teams", "").split(",")
            if team.strip()
        ]
        try:
            db.save_way_plan(
                areas,
                fuels,
                rotations,
                teams,
                request.form.get("cycle_anchor", ""),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Way Plan saved.", "success")
            return redirect(url_for("admin_ways"))

    return render_template("admin_ways.html", plan=db.get_way_plan_admin())


@app.route("/admin/ways/add", methods=["POST"])
def admin_way_add():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_way(request.form.get("way", ""))
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Way added.", "success")
    return redirect(url_for("admin_ways"))


@app.route("/admin/ways/<path:way>/delete", methods=["POST"])
def admin_way_delete(way):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.delete_way(way)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(f"{way} deleted from the Way Plan.", "success")
    return redirect(url_for("admin_ways"))


@app.route("/admin/way-history")
def admin_way_history():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    date_from = request.args.get("from", "").strip() or None
    date_to = request.args.get("to", "").strip() or None
    try:
        rows = db.get_way_assignment_history(date_from, date_to)
    except ValueError as exc:
        flash(str(exc), "danger")
        rows = []
    return render_template(
        "admin_way_history.html",
        rows=rows,
        date_from=date_from,
        date_to=date_to,
    )


@app.route("/admin/reps/add", methods=["GET", "POST"])
def admin_rep_add():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if request.method == "POST":

        code = request.form.get("code", "").strip()
        name = request.form.get("name", "").strip()
        username = request.form.get("mobile_username", "").strip().lower() or None
        password = request.form.get("mobile_password", "")
        team = request.form.get("team", "").strip()

        if not code or not name:
            flash("Both Code and Name are required.", "danger")
            return render_template("rep_form.html", mode="add", rep=None)

        if bool(username) != bool(password):
            flash("Provide both a mobile username and password, or leave both blank.", "danger")
            return render_template("rep_form.html", mode="add", rep=None)
        if username and not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
            flash("Mobile username must be 3–64 characters: letters, numbers, dot, underscore, or hyphen.", "danger")
            return render_template("rep_form.html", mode="add", rep=None)
        if password and len(password) < 8:
            flash("Mobile passwords must be at least 8 characters.", "danger")
            return render_template("rep_form.html", mode="add", rep=None)

        try:
            db.add_rep(
                code,
                name,
                username=username,
                password_hash=generate_password_hash(password) if password else None,
                team=team,
            )
        except sqlite3.IntegrityError:
            flash("That mobile username is already assigned to another rep.", "danger")
            return render_template("rep_form.html", mode="add", rep=None)

        flash(f"Added sales rep \"{code} ({name})\".", "success")

        return redirect(url_for("admin_reps"))

    return render_template("rep_form.html", mode="add", rep=None)


@app.route("/admin/reps/<int:rep_id>/edit", methods=["GET", "POST"])
def admin_rep_edit(rep_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    rep = db.get_rep(rep_id)

    if rep is None:
        flash("Sales rep not found.", "danger")
        return redirect(url_for("admin_reps"))

    if request.method == "POST":

        code = request.form.get("code", "").strip()
        name = request.form.get("name", "").strip()
        active = request.form.get("active") == "on"
        username = request.form.get("mobile_username", "").strip().lower() or None
        password = request.form.get("mobile_password", "")
        team = request.form.get("team", "").strip()

        if not code or not name:
            flash("Both Code and Name are required.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)

        if username and not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
            flash("Mobile username must be 3–64 characters: letters, numbers, dot, underscore, or hyphen.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)
        if password and len(password) < 8:
            flash("Mobile passwords must be at least 8 characters.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)
        if username and username != (rep.get("mobile_username") or "") and not password:
            flash("Set a new password when changing the mobile username.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)
        if password and not username:
            flash("Set a mobile username before setting its password.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)

        try:
            db.update_rep(
                rep_id,
                code,
                name,
                active,
                username=username,
                password_hash=generate_password_hash(password) if password else None,
                team=team,
            )
        except sqlite3.IntegrityError:
            flash("That mobile username is already assigned to another rep.", "danger")
            return render_template("rep_form.html", mode="edit", rep=rep)

        flash(f"Updated sales rep \"{code} ({name})\".", "success")

        return redirect(url_for("admin_reps"))

    return render_template("rep_form.html", mode="edit", rep=rep)


@app.route("/admin/reps/<int:rep_id>/delete", methods=["POST"])
def admin_rep_delete(rep_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    try:
        db.delete_rep(rep_id)
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("admin_reps"))

    flash("Sales rep deleted.", "success")

    return redirect(url_for("admin_reps"))


@app.route("/admin/reps/<int:rep_id>/revoke-mobile-session", methods=["POST"])
def admin_rep_revoke_mobile_session(rep_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if db.revoke_mobile_session(rep_id):
        flash("The rep's active mobile session was revoked.", "success")
    else:
        flash("No active mobile session was found for that rep.", "info")
    return redirect(url_for("admin_reps"))


@app.route("/admin/printers", methods=["GET", "POST"])
def admin_printers():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    user_key = current_printer_user_key()
    device_key = requested_printer_device_key()
    if request.method == "POST":
        action = request.form.get("action", "add")
        try:
            if action == "add":
                db.add_printer_profile(
                    user_key,
                    device_key,
                    request.form.get("name", ""),
                    request.form.get("connection", ""),
                    request.form.get("paper", ""),
                    request.form.get("width_mm"),
                    request.form.get("is_default") == "on",
                )
                flash("Printer saved for this device.", "success")
            elif action == "default":
                db.set_printer_default(user_key, request.form.get("profile_id"))
                flash("Default printer updated for its device.", "success")
            elif action == "delete":
                db.delete_printer_profile(user_key, request.form.get("profile_id"))
                flash("Printer removed.", "success")
            else:
                raise ValueError("Choose a valid printer action.")
        except ValueError as exc:
            flash(str(exc), "danger")
        return redirect(url_for("admin_printers", d=device_key))
    profiles = db.get_printer_profiles(user_key)
    current_default = next(
        (
            profile for profile in profiles
            if profile["device_key"] == device_key and profile["is_default"]
        ),
        None,
    )
    return render_template(
        "admin_printers.html",
        profiles=profiles,
        device_key=device_key,
        current_default=current_default,
    )


@app.route("/admin/orders")
def admin_orders():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    date_filter = request.args.get("date", "").strip() or None

    orders = db.get_all_orders(date_filter=date_filter)
    summary = db.get_order_summary(date_filter=date_filter)
    rep_breakdown = db.get_orders_by_rep(date_filter=date_filter)
    available_dates = db.get_order_dates()
    today = datetime.now().strftime("%Y-%m-%d")

    return render_template(
        "admin_orders.html",
        orders=orders,
        summary=summary,
        rep_breakdown=rep_breakdown,
        available_dates=available_dates,
        selected_date=date_filter,
        today=today
    )


@app.route("/admin/deliveries")
def admin_deliveries():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    requested_date = request.args.get("date", "").strip()
    try:
        if requested_date:
            datetime.strptime(requested_date, "%Y-%m-%d")
    except ValueError:
        flash("Date must use YYYY-MM-DD format.", "danger")
        requested_date = ""
    orders, reps = db.get_delivery_board()
    day = requested_date or datetime.now().strftime("%Y-%m-%d")
    return render_template(
        "admin_deliveries.html",
        orders=orders,
        reps=reps,
        stock_locations=_staff_stock_locations(),
        handovers=db.get_delivery_handovers(day),
        selected_date=day,
        gps_mismatch_count=len(db.get_delivery_gps_mismatches()),
    )


@app.route("/admin/mobile-loadouts")
def admin_mobile_loadouts():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    requested_date = request.args.get("date", "").strip()
    if requested_date:
        try:
            if date.fromisoformat(requested_date).isoformat() != requested_date:
                raise ValueError
        except ValueError:
            flash("Date must use YYYY-MM-DD format.", "danger")
            return redirect(url_for("admin_mobile_loadouts"))
    selected_date = requested_date or date.today().isoformat()
    return render_template(
        "admin_mobile_loadouts.html",
        selected_date=selected_date,
        loadouts=db.get_mobile_loadouts(load_date=selected_date),
    )


@app.route("/admin/mobile-pending-vouchers")
def admin_mobile_pending_vouchers():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    return render_template(
        "admin_mobile_pending_vouchers.html",
        vouchers=db.get_mobile_pending_vouchers(limit=500),
    )


@app.route("/admin/deliveries/gps-review")
def admin_delivery_gps_review():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    requested_from = request.args.get("from", "").strip()
    requested_to = request.args.get("to", "").strip()
    try:
        if requested_from:
            datetime.strptime(requested_from, "%Y-%m-%d")
        if requested_to:
            datetime.strptime(requested_to, "%Y-%m-%d")
    except ValueError:
        flash("Date filters must use YYYY-MM-DD format.", "danger")
        requested_from = ""
        requested_to = ""
    reps = db.get_delivery_gps_review_reps()
    try:
        selected_rep_id = int(request.args.get("rep_id", "0") or "0")
    except ValueError:
        selected_rep_id = 0
    available_rep_ids = {rep["id"] for rep in reps}
    if selected_rep_id not in available_rep_ids:
        selected_rep_id = 0
    mismatches = db.get_delivery_gps_mismatches(
        include_reviewed=True,
        rep_id=selected_rep_id or None,
        from_date=requested_from or None,
        to_date=requested_to or None,
    )
    return render_template(
        "admin_delivery_gps_review.html",
        settings=db.get_delivery_gps_settings(),
        reps=reps,
        selected_rep_id=selected_rep_id,
        selected_from_date=requested_from,
        selected_to_date=requested_to,
        mismatches=mismatches,
        open_count=sum(1 for mismatch in mismatches if not mismatch["reviewed_at"]),
    )


@app.route("/admin/deliveries/gps-settings", methods=["POST"])
def admin_delivery_gps_settings():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.save_delivery_gps_settings(
            request.form.get("mismatch_threshold_m", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Delivery GPS mismatch threshold saved.", "success")
    return redirect(url_for(
        "admin_delivery_gps_review",
        **{
            "from": request.form.get("from", ""),
            "to": request.form.get("to", ""),
            "rep_id": request.form.get("rep_id", ""),
        },
    ))


@app.route(
    "/admin/deliveries/gps-review/<int:attempt_id>/review", methods=["POST"]
)
def admin_delivery_gps_mismatch_review(attempt_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.mark_delivery_gps_mismatch_reviewed(
            attempt_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(f"GPS discrepancy for delivery attempt #{attempt_id} reviewed.", "success")
    return redirect(url_for(
        "admin_delivery_gps_review",
        **{
            "from": request.form.get("from", ""),
            "to": request.form.get("to", ""),
            "rep_id": request.form.get("rep_id", ""),
        },
    ))


@app.route("/admin/deliveries/<int:order_id>/assign", methods=["POST"])
def admin_delivery_assign(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        rep_id = int(request.form.get("rep_id", ""))
        location_id = _require_stock_location_access(
            request.form.get("location_id", "1")
        )
        db.assign_delivery_order(
            order_id,
            rep_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
            location_id=location_id,
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Choose a valid delivery rep.", "danger")
    else:
        flash(f"Order #{order_id} assigned for delivery.", "success")
    return redirect(url_for("admin_deliveries"))


@app.route("/admin/deliveries/handovers/<int:handover_id>/verify", methods=["POST"])
def admin_delivery_handover_verify(handover_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.verify_delivery_handover(
            handover_id,
            request.form.get("received_cash", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Cash handover verified.", "success")
    return redirect(url_for(
        "admin_deliveries",
        date=request.form.get("date", "").strip() or datetime.now().strftime("%Y-%m-%d"),
    ))


@app.route("/admin/returns", methods=["GET", "POST"])
def admin_returns():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    locations = _staff_stock_locations()
    if not locations:
        abort(403)
    allowed_location_ids = {location["id"] for location in locations}
    if request.method == "POST":
        try:
            order_id = request.form.get("order_id") or None
            location_id = (
                db.get_product_return_location(order_id)
                if order_id is not None
                else request.form.get("location_id", str(locations[0]["id"]))
            )
            location_id = _require_stock_location_access(location_id)
            return_id = db.record_product_return(
                request.form.get("product_pk", ""),
                request.form.get("quantity", ""),
                request.form.get("kind", ""),
                request.form.get("reason", ""),
                request.form.get("amount", "0"),
                order_id,
                location_id=location_id,
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash(f"Return RET-{return_id} recorded for finance check.", "success")
        return redirect(url_for("admin_returns"))
    return render_template(
        "admin_returns.html",
        products=db.get_inventory_products(locations[0]["id"]),
        orders=db.get_return_orders(location_ids=allowed_location_ids),
        returns=db.get_product_returns(location_ids=allowed_location_ids),
        stock_locations=locations,
        selected_location_id=locations[0]["id"],
    )


@app.route("/admin/returns/<int:return_id>/check", methods=["POST"])
def admin_return_check(return_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    location_id = db.get_product_return_location_id(return_id)
    if location_id is not None:
        _require_stock_location_access(location_id)
    try:
        db.check_product_return(
            return_id, actor=session.get("admin_username", ADMIN_USERNAME)
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(f"Return RET-{return_id} checked.", "success")
    return redirect(url_for("admin_returns"))


@app.route("/admin/areas", methods=["GET", "POST"])
def admin_areas():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        name = request.form.get("name", "")
        try:
            added = db.add_area(name)
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash(
                "Area added." if added else "That area is already listed.",
                "success" if added else "info",
            )
        return redirect(url_for("admin_areas"))
    return render_template("admin_areas.html", areas=db.get_area_directory())


@app.route("/admin/areas/<int:area_id>/delete", methods=["POST"])
def admin_area_delete(area_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if db.delete_area(area_id):
        flash("Area removed from the area list.", "success")
    else:
        flash("Area not found.", "danger")
    return redirect(url_for("admin_areas"))


@app.route("/admin/outlets", methods=["GET", "POST"])
def admin_outlets():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        area = request.form.get("area", "").strip()
        note = request.form.get("note", "").strip()
        raw_type = request.form.get("shop_type", "").strip()
        raw_limit = request.form.get("credit_limit", "").strip()
        credit_limit = None
        if raw_limit:
            try:
                credit_limit = float(raw_limit)
            except ValueError:
                flash("Credit limit must be a valid amount.", "danger")
                return redirect(url_for("admin_outlets"))
            if not math.isfinite(credit_limit) or credit_limit < 0:
                flash("Credit limit must be zero or greater.", "danger")
                return redirect(url_for("admin_outlets"))
        try:
            db.create_outlet(
                name,
                area,
                note,
                raw_type if raw_type in SHOP_TYPE_KEYS else None,
                credit_limit,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash(f"Outlet “{name}” added.", "success")
        return redirect(url_for("admin_outlets"))

    outlets = db.get_all_outlets()
    location_settings = db.get_outlet_location_settings()
    all_duplicate_candidates = db.get_outlet_merge_candidates(include_dismissed=True)
    dismissed_candidates = [
        candidate for candidate in all_duplicate_candidates
        if candidate["dismissed"]
    ]
    show_dismissed = request.args.get("show_dismissed") == "1"
    duplicate_candidates = [
        candidate for candidate in all_duplicate_candidates
        if show_dismissed or not candidate["dismissed"]
    ]
    return render_template(
        "admin_outlets.html",
        outlets=outlets,
        duplicate_candidates=duplicate_candidates,
        dismissed_count=len(dismissed_candidates),
        show_dismissed=show_dismissed,
        duplicate_radius_m=location_settings["duplicate_radius_m"],
        shop_type_options=SHOP_TYPE_OPTIONS,
    )


@app.route("/admin/outlets/location-settings", methods=["GET", "POST"])
def admin_outlet_location_settings():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    settings = db.get_outlet_location_settings()
    if request.method == "POST":
        submitted_settings = {
            "duplicate_radius_m": request.form.get("duplicate_radius_m", ""),
            "office_latitude": request.form.get("office_latitude", ""),
            "office_longitude": request.form.get("office_longitude", ""),
        }
        try:
            db.save_outlet_location_settings(
                submitted_settings["duplicate_radius_m"],
                submitted_settings["office_latitude"],
                submitted_settings["office_longitude"],
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            settings.update(submitted_settings)
        else:
            flash("Outlet GPS settings saved.", "success")
            return redirect(url_for("admin_outlet_location_settings"))
    return render_template(
        "admin_outlet_location_settings.html",
        settings=settings,
    )


@app.route("/admin/outlets/<int:outlet_id>")
def admin_outlet_detail(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    outlet = db.get_outlet(outlet_id)
    if outlet is None:
        flash("Outlet not found.", "danger")
        return redirect(url_for("admin_outlets"))
    shop_account = db.get_shop_account_for_outlet(outlet_id)
    return render_template(
        "admin_outlet_detail.html",
        outlet=outlet,
        shop_type_options=SHOP_TYPE_OPTIONS,
        shop_account=shop_account,
        can_manage_shop_account=_can_manage_owner_accounts(current_staff_user()),
        shop_passkey_configured=bool(
            shop_account and db.get_shop_credential(shop_account["id"])
        ),
        shop_sessions=(
            db.get_shop_active_sessions(shop_account["id"])
            if shop_account
            else []
        ),
        webauthn_ready=FIDO2_AVAILABLE,
    )


@app.route("/admin/outlets/<int:outlet_id>/shop-account", methods=["POST"])
def admin_outlet_shop_account(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    existing = db.get_shop_account_for_outlet(outlet_id)
    username = request.form.get("username", "").strip()
    if not username and existing:
        username = existing["username"]
    password = request.form.get("password", "")
    active = request.form.get("active") == "on"
    if password and len(password) < 8:
        flash("Shop passwords must contain at least 8 characters.", "danger")
        return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))

    try:
        db.save_shop_account(
            outlet_id,
            username,
            generate_password_hash(password) if password else None,
            active,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    except sqlite3.IntegrityError:
        flash("That shop username is already in use.", "danger")
    else:
        flash(
            "Shop account updated." if existing else "Shop account created.",
            "success",
        )
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route(
    "/admin/outlets/<int:outlet_id>/shop-sessions/revoke",
    methods=["POST"],
)
def admin_outlet_shop_sessions_revoke(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    account = db.get_shop_account_for_outlet(outlet_id)
    if account is None:
        flash("This outlet does not have a shop account.", "info")
    elif db.revoke_shop_sessions(account["id"]):
        flash("All active shop sessions have been revoked.", "success")
    else:
        flash("The shop account could not be found.", "danger")
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route(
    "/admin/outlets/<int:outlet_id>/shop-sessions/<int:session_id>/revoke",
    methods=["POST"],
)
def admin_outlet_shop_session_revoke(outlet_id, session_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    account = db.get_shop_account_for_outlet(outlet_id)
    if account and db.revoke_shop_session(account["id"], session_id):
        flash("The selected shop session has been revoked.", "success")
    else:
        flash("The selected active shop session was not found.", "info")
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route(
    "/admin/outlets/<int:outlet_id>/shop-sessions/<int:session_id>/rename",
    methods=["POST"],
)
def admin_outlet_shop_session_rename(outlet_id, session_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    account = db.get_shop_account_for_outlet(outlet_id)
    if account is None:
        flash("This outlet does not have a shop account.", "info")
        return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))
    try:
        renamed = db.rename_shop_session(
            account["id"],
            session_id,
            request.form.get("device_name", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(
            "Device name saved." if renamed else "The active shop session was not found.",
            "success" if renamed else "info",
        )
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/admin/devices")
def admin_devices():
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    return render_template(
        "admin_devices.html",
        staff_devices=db.get_active_staff_sessions(),
        mobile_devices=db.get_mobile_device_sessions(),
        shop_devices=db.get_all_shop_active_sessions(),
    )


@app.route("/admin/devices/staff/<int:session_id>/rename", methods=["POST"])
def admin_staff_device_rename(session_id):
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    try:
        renamed = db.rename_staff_session(
            session_id, request.form.get("device_name", "")
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(
            "Device name saved." if renamed else "Active staff session not found.",
            "success" if renamed else "info",
        )
    return redirect(url_for("admin_devices"))


@app.route("/admin/devices/staff/<int:session_id>/revoke", methods=["POST"])
def admin_staff_device_revoke(session_id):
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    if db.revoke_staff_session(session_id):
        flash("The selected staff session was revoked.", "success")
    else:
        flash("Active staff session not found.", "info")
    return redirect(url_for("admin_devices"))


@app.route("/admin/devices/mobile/<int:rep_id>/rename", methods=["POST"])
def admin_mobile_device_rename(rep_id):
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    try:
        renamed = db.rename_mobile_device(rep_id, request.form.get("device_name", ""))
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(
            "Device name saved." if renamed else "No active mobile session was found.",
            "success" if renamed else "info",
        )
    return redirect(url_for("admin_devices"))


@app.route("/admin/push-monitor")
def admin_push_monitor():
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    return render_template(
        "admin_push_monitor.html",
        monitor=db.get_push_monitor_data(),
    )


@app.route(
    "/admin/push-monitor/subscriptions/<int:subscription_id>/rename",
    methods=["POST"],
)
def admin_push_device_rename(subscription_id):
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    try:
        renamed = db.rename_push_subscription(
            subscription_id, request.form.get("device_name", "")
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(
            "Device name saved." if renamed else "Push subscription not found.",
            "success" if renamed else "info",
        )
    return redirect(url_for("admin_push_monitor"))


@app.route(
    "/admin/outlets/<int:outlet_id>/shop-passkey-link",
    methods=["POST"],
)
def admin_outlet_shop_passkey_link(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    account = db.get_shop_account_for_outlet(outlet_id)
    if account is None:
        flash("Create the shop account before issuing a passkey setup link.", "danger")
        return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))
    if not FIDO2_AVAILABLE:
        flash("Passkey support is unavailable; install the configured fido2 dependency.", "danger")
        return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))

    token = secrets.token_urlsafe(32)
    try:
        db.issue_shop_setup_token(
            account["id"],
            token,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        setup_url = request.url_root.rstrip("/") + url_for(
            "shop_passkey_setup", token=token
        )
        flash(
            f"Passkey setup link (expires in 7 days; one use): {setup_url}",
            "success",
        )
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/shop/login", methods=["GET", "POST"])
def shop_login():
    if session.get("shop_account_id"):
        account = db.get_shop_account_by_id(session["shop_account_id"])
        if (
            account
            and account["active"]
            and account["session_version"] == session.get("shop_session_version")
            and db.touch_shop_session(
                account["id"],
                session.get("shop_session_version"),
                session.get("shop_session_token"),
            )
        ):
            return redirect(url_for("shop_catalog"))
        session.pop("shop_account_id", None)
        session.pop("shop_session_version", None)
        session.pop("shop_session_token", None)

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        remote_addr = request.remote_addr or ""
        locked = db.is_shop_login_locked(username, remote_addr)
        account = None if locked else db.get_shop_account_for_login(username)
        password_hash = (
            account["password_hash"]
            if account and account["active"]
            else DUMMY_PASSWORD_HASH
        )
        password_matches = check_password_hash(password_hash, password)
        if (
            account is None
            or not account["active"]
            or locked
            or not password_matches
        ):
            if not locked:
                db.record_shop_login_failure(username, remote_addr)
            flash("Invalid username or password.", "danger")
        else:
            db.clear_shop_login_failures(username, remote_addr)
            try:
                _start_shop_session(account["id"], account["session_version"])
            except db.ShopSessionLimitError:
                flash(
                    "This shop account is already signed in on another device. Contact the office to release it.",
                    "danger",
                )
            except ValueError:
                flash("The shop account changed during sign-in. Please try again.", "danger")
            else:
                return redirect(url_for("shop_catalog"))
    return render_template(
        "shop_login.html",
        webauthn_ready=FIDO2_AVAILABLE,
    )


@app.route("/shop/login/begin", methods=["POST"])
def shop_login_begin():
    payload = get_json_payload()
    username = str(payload.get("username") or "").strip()
    remote_addr = request.remote_addr or ""
    if db.is_login_locked("passkey", username, remote_addr):
        return jsonify({"ok": False, "error": "not_ready"}), 200
    db.record_login_failure(
        "passkey", username, remote_addr, threshold=20
    )
    account = db.get_shop_account_for_login(username)
    credential = (
        db.get_shop_credential(account["id"])
        if account and account["active"]
        else None
    )
    if credential is None:
        return jsonify({"ok": False, "error": "not_ready"}), 200
    server = _shop_webauthn_server()
    if server is None:
        return jsonify({"ok": False, "error": "unavailable"}), 503
    try:
        stored = AttestedCredentialData(bytes(credential["credential_data"]))
    except ValueError:
        return jsonify({"ok": False, "error": "not_ready"}), 200
    options, state = server.authenticate_begin(
        [stored],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    public_options = _webauthn_jsonable(options)
    challenge = public_options["challenge"]
    try:
        db.create_shop_webauthn_challenge(
            account["id"],
            "login",
            challenge,
            state,
        )
    except ValueError:
        return jsonify({"ok": False, "error": "failed"}), 401
    session["shop_auth_challenge"] = challenge
    session["shop_auth_account_id"] = account["id"]
    session["shop_auth_session_version"] = account["session_version"]
    return jsonify({"ok": True, "options": public_options})


@app.route("/shop/login/finish", methods=["POST"])
def shop_login_finish():
    challenge = session.pop("shop_auth_challenge", None)
    account_id = session.pop("shop_auth_account_id", None)
    session_version = session.pop("shop_auth_session_version", None)
    payload = get_json_payload()
    if not challenge or not account_id or session_version is None:
        return jsonify({"ok": False, "error": "stale"}), 400
    state = db.consume_shop_webauthn_challenge(
        account_id,
        "login",
        challenge,
    )
    if state is None:
        return jsonify({"ok": False, "error": "stale"}), 400
    server = _shop_webauthn_server()
    if server is None:
        return jsonify({"ok": False, "error": "unavailable"}), 503
    account = db.get_shop_account_by_id(account_id)
    credential = db.get_shop_credential(account_id) if account else None
    if (
        account is None
        or not account["active"]
        or account["session_version"] != session_version
        or credential is None
    ):
        return jsonify({"ok": False, "error": "failed"}), 401
    try:
        stored = AttestedCredentialData(bytes(credential["credential_data"]))
        raw_id = websafe_decode(payload.get("rawId") or payload.get("id") or "")
        if stored.credential_id != raw_id:
            raise ValueError("Unknown credential.")
        server.authenticate_complete(state, [stored], payload)
        auth_response = AuthenticationResponse.from_dict(payload)
        sign_count = auth_response.response.authenticator_data.counter
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "failed"}), 401

    if not db.update_shop_passkey_sign_count(
        account_id,
        session_version,
        credential["sign_count"],
        sign_count,
    ):
        return jsonify({"ok": False, "error": "failed"}), 401
    try:
        _start_shop_session(account_id, session_version)
    except db.ShopSessionLimitError:
        return jsonify({"ok": False, "error": "device_limit"}), 409
    except ValueError:
        return jsonify({"ok": False, "error": "failed"}), 401
    db.clear_login_failures(
        "passkey", account["username"], request.remote_addr or ""
    )
    return jsonify({"ok": True, "redirect": url_for("shop_catalog")})


@app.route("/shop/passkey-setup/<token>")
def shop_passkey_setup(token):
    setup = db.get_shop_setup_details(token)
    if setup is None:
        return render_template("shop_passkey_setup.html", setup=None)
    return render_template(
        "shop_passkey_setup.html",
        setup=setup,
        token=token,
        webauthn_ready=FIDO2_AVAILABLE,
    )


@app.route("/shop/passkey-setup/<token>/begin", methods=["POST"])
def shop_passkey_setup_begin(token):
    setup = db.get_shop_setup_details(token)
    if setup is None or db.get_shop_credential(setup["id"]):
        return jsonify({"ok": False, "error": "link"}), 400
    server = _shop_webauthn_server()
    if server is None:
        return jsonify({"ok": False, "error": "unavailable"}), 503
    user = PublicKeyCredentialUserEntity(
        id=f"shop-{setup['id']}".encode("utf-8"),
        name=setup["username"],
        display_name=setup["outlet_name"],
    )
    options, state = server.register_begin(
        user,
        credentials=[],
        resident_key_requirement=ResidentKeyRequirement.PREFERRED,
        user_verification=UserVerificationRequirement.REQUIRED,
        authenticator_attachment=AuthenticatorAttachment.PLATFORM,
    )
    public_options = _webauthn_jsonable(options)
    challenge = public_options["challenge"]
    try:
        db.create_shop_webauthn_challenge(
            setup["id"],
            "registration",
            challenge,
            state,
            setup_token=token,
        )
    except ValueError:
        return jsonify({"ok": False, "error": "link"}), 400
    session["shop_registration_challenge"] = challenge
    session["shop_registration_account_id"] = setup["id"]
    session["shop_registration_token"] = token
    return jsonify({"ok": True, "options": public_options})


@app.route("/shop/passkey-setup/<token>/finish", methods=["POST"])
def shop_passkey_setup_finish(token):
    challenge = session.pop("shop_registration_challenge", None)
    account_id = session.pop("shop_registration_account_id", None)
    session_token = session.pop("shop_registration_token", None)
    payload = get_json_payload()
    if (
        not challenge
        or not account_id
        or session_token is None
        or not secrets.compare_digest(str(session_token), token)
    ):
        return jsonify({"ok": False, "error": "stale"}), 400
    state = db.consume_shop_webauthn_challenge(
        account_id,
        "registration",
        challenge,
        setup_token=token,
    )
    if state is None:
        return jsonify({"ok": False, "error": "stale"}), 400
    server = _shop_webauthn_server()
    if server is None:
        return jsonify({"ok": False, "error": "unavailable"}), 503
    setup = db.get_shop_setup_details(token)
    if setup is None or setup["id"] != account_id:
        return jsonify({"ok": False, "error": "link"}), 400
    try:
        auth_data = server.register_complete(state, payload)
        credential_data = auth_data.credential_data
        if credential_data is None:
            raise ValueError("Credential data is missing.")
        account = db.complete_shop_passkey(
            account_id,
            token,
            bytes(credential_data),
            auth_data.counter or 0,
        )
    except (KeyError, TypeError, ValueError, sqlite3.IntegrityError):
        return jsonify({"ok": False, "error": "failed"}), 400
    try:
        _start_shop_session(account["id"], account["session_version"])
    except db.ShopSessionLimitError:
        return jsonify({"ok": False, "error": "device_limit"}), 409
    except ValueError:
        return jsonify({"ok": False, "error": "failed"}), 401
    return jsonify({"ok": True, "redirect": url_for("shop_catalog")})


@app.route("/shop/logout", methods=["POST"])
def shop_logout():
    shop_account_id = session.get("shop_account_id")
    if shop_account_id and session.get("shop_session_token"):
        db.revoke_shop_session_token(
            shop_account_id,
            session.get("shop_session_token"),
        )
    session.pop("shop_account_id", None)
    session.pop("shop_session_version", None)
    session.pop("shop_session_token", None)
    flash("Signed out of the shop account.", "success")
    return redirect(url_for("shop_login"))


@app.route("/shop")
def shop_home():
    return redirect(url_for("shop_catalog"))


@app.route("/shop/catalog")
def shop_catalog():
    account = g.shop_account
    tier = db.shop_price_tier(account["shop_type"])
    if tier is None:
        flash("This outlet has no supported price tier. Contact the office.", "danger")
        return render_template(
            "shop_catalog.html", account=account, tier=None, products=[]
        )
    products = db.get_shop_products(tier)
    offline_snapshot = {
        "shop_account_id": account["id"],
        "outlet_name": account["outlet_name"],
        "tier": tier,
        "products": [
            {
                key: product.get(key)
                for key in (
                    "id",
                    "product_id",
                    "product_name",
                    "category",
                    "unit",
                    "price",
                )
            }
            for product in products
        ],
    }
    return render_template(
        "shop_catalog.html",
        account=account,
        tier=tier,
        products=products,
        offline_snapshot=offline_snapshot,
        client_order_key=str(uuid.uuid4()),
    )


@app.route("/shop/order", methods=["POST"])
def shop_order_submit():
    account = g.shop_account
    raw_key = request.form.get("client_order_key", "").strip()
    try:
        client_order_key = str(uuid.UUID(raw_key))
    except (TypeError, ValueError, AttributeError):
        flash("Order could not be submitted. Reload the catalog and try again.", "danger")
        return redirect(url_for("shop_catalog"))

    items = []
    try:
        for field, raw_quantity in request.form.items():
            if not field.startswith("qty_"):
                continue
            product_pk = int(field[4:])
            if not raw_quantity.strip():
                continue
            quantity = int(raw_quantity)
            if quantity == 0:
                continue
            if quantity < 1 or quantity > 999:
                raise ValueError("Quantities must be whole numbers from 1 to 999.")
            items.append({"product_pk": product_pk, "quantity": quantity})
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("shop_catalog"))
    if not items:
        flash("Add at least one product before submitting the order.", "danger")
        return redirect(url_for("shop_catalog"))

    try:
        order_id, _retail, _wholesale = db.create_order(
            f"Shop account: {account['username']}",
            items,
            outlet_name=account["outlet_name"],
            idempotency_key=f"shop:{account['id']}:{client_order_key}",
            source="shop-account",
            shop_account_id=account["id"],
            shop_session_version=account["session_version"],
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("shop_catalog"))
    if order_id is None:
        flash("No available products were included in this order.", "danger")
        return redirect(url_for("shop_catalog"))
    flash("Order submitted.", "success")
    return redirect(url_for("shop_order_detail", order_id=order_id))


@app.route("/shop/offline-orders/sync", methods=["POST"])
def shop_offline_order_sync():
    account = g.shop_account
    payload = get_json_payload()
    if str(payload.get("shop_account_id")) != str(account["id"]):
        return jsonify({"error": "Sign in to the shop account that created these orders."}), 403

    orders = payload.get("orders")
    if not isinstance(orders, list) or not orders or len(orders) > 50:
        return jsonify({"error": "Provide between 1 and 50 offline orders."}), 400

    results = []
    seen_keys = set()
    for offline_order in orders:
        if not isinstance(offline_order, dict):
            results.append({"ok": False, "error": "Invalid offline order."})
            continue

        raw_key = offline_order.get("client_order_key")
        try:
            order_key = str(uuid.UUID(str(raw_key)))
            if order_key != str(raw_key).lower():
                raise ValueError
        except (ValueError, AttributeError):
            results.append({
                "client_order_key": raw_key,
                "ok": False,
                "error": "Order ID must be a UUID.",
            })
            continue
        if order_key in seen_keys:
            results.append({
                "client_order_key": order_key,
                "ok": False,
                "error": "The same offline order was included more than once.",
            })
            continue
        seen_keys.add(order_key)

        raw_items = offline_order.get("items")
        if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 100:
            results.append({
                "client_order_key": order_key,
                "ok": False,
                "error": "Each offline order must contain between 1 and 100 products.",
            })
            continue

        quantities = {}
        invalid_item = False
        for item in raw_items:
            if not isinstance(item, dict):
                invalid_item = True
                break
            product_pk = item.get("product_pk")
            quantity = item.get("quantity")
            if (
                isinstance(product_pk, bool)
                or not isinstance(product_pk, int)
                or product_pk < 1
                or isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity < 1
            ):
                invalid_item = True
                break
            quantities[product_pk] = quantities.get(product_pk, 0) + quantity
            if quantities[product_pk] > 999:
                invalid_item = True
                break
        if invalid_item or not quantities or len(quantities) > 100:
            results.append({
                "client_order_key": order_key,
                "ok": False,
                "error": "Products and quantities must be valid; each quantity is limited to 999.",
            })
            continue

        try:
            order_id, _retail, _wholesale = db.create_order(
                f"Shop account: {account['username']}",
                [
                    {"product_pk": product_pk, "quantity": quantity}
                    for product_pk, quantity in quantities.items()
                ],
                outlet_name=account["outlet_name"],
                idempotency_key=f"shop:{account['id']}:{order_key}",
                source="shop-account",
                shop_account_id=account["id"],
                shop_session_version=account["session_version"],
                offline=True,
            )
        except ValueError as exc:
            results.append({
                "client_order_key": order_key,
                "ok": False,
                "error": str(exc),
            })
            continue

        if order_id is None:
            results.append({
                "client_order_key": order_key,
                "ok": False,
                "error": "No available products were included in this order.",
            })
            continue

        order, _items = db.get_shop_order(account["id"], order_id)
        results.append({
            "client_order_key": order_key,
            "ok": True,
            "order_id": order_id,
            "total_due": order["total_due"],
        })

    return jsonify({"results": results})


@app.route("/shop/offline")
def shop_offline_shell():
    return render_template("shop_offline.html")


@app.route("/shop/orders")
def shop_orders():
    account = g.shop_account
    return render_template(
        "shop_orders.html",
        account=account,
        orders=db.get_shop_orders(account["id"]),
    )


@app.route("/shop/orders/<int:order_id>")
def shop_order_detail(order_id):
    account = g.shop_account
    order, items = db.get_shop_order(account["id"], order_id)
    if order is None:
        abort(404)
    for item in items:
        item["line_total"] = round(
            float(item["unit_price"] or 0) * int(item["quantity"] or 0)
            - float(item["line_discount"] or 0),
            2,
        )
    return render_template(
        "shop_order_detail.html",
        account=account,
        order=order,
        items=items,
    )


@app.route("/admin/outlets/<int:outlet_id>/location/reset", methods=["POST"])
def admin_outlet_location_reset(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.reset_outlet_location(outlet_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash(
            "Outlet map pin reset. Previously recorded visit locations remain in history.",
            "success",
        )
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/admin/outlets/<int:outlet_id>/edit", methods=["POST"])
def admin_outlet_edit(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    raw_limit = request.form.get("credit_limit", "").strip()
    credit_limit = None
    if raw_limit:
        try:
            credit_limit = float(raw_limit)
        except ValueError:
            flash("Credit limit must be a valid amount.", "danger")
            return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))
        if not math.isfinite(credit_limit) or credit_limit < 0:
            flash("Credit limit must be zero or greater.", "danger")
            return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))
    raw_type = request.form.get("shop_type", "").strip()
    try:
        db.update_outlet(
            outlet_id,
            request.form.get("name", ""),
            request.form.get("area", ""),
            request.form.get("note", ""),
            raw_type if raw_type in SHOP_TYPE_KEYS else None,
            credit_limit,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Outlet details updated.", "success")
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/admin/outlets/<int:outlet_id>/aliases", methods=["POST"])
def admin_outlet_alias_add(outlet_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_outlet_alias(outlet_id, request.form.get("alias", ""))
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Outlet alias added.", "success")
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/admin/outlets/<int:outlet_id>/aliases/<int:alias_id>/delete", methods=["POST"])
def admin_outlet_alias_delete(outlet_id, alias_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    db.delete_outlet_alias(outlet_id, alias_id)
    flash("Outlet alias removed.", "success")
    return redirect(url_for("admin_outlet_detail", outlet_id=outlet_id))


@app.route("/admin/outlets/merge", methods=["POST"])
def admin_outlet_merge():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        source_id = int(request.form.get("source_id", ""))
        target_id = int(request.form.get("target_id", ""))
        result = db.merge_outlets(
            source_id,
            target_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc), "danger")
    else:
        flash(
            f"Outlet “{result['source_name']}” merged into "
            f"“{result['target_name']}”. "
            f"{result['orders_moved']} orders and {result['visits_moved']} visits moved.",
            "success",
        )
    return redirect(url_for("admin_outlets"))


@app.route("/admin/outlets/duplicates/dismiss", methods=["POST"])
def admin_outlet_duplicate_dismiss():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        first_id = int(request.form.get("first_id", ""))
        second_id = int(request.form.get("second_id", ""))
        db.set_outlet_duplicate_dismissed(
            first_id,
            second_id,
            True,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc), "danger")
    else:
        flash("Duplicate suggestion marked as separate outlets.", "success")
    return redirect(url_for("admin_outlets"))


@app.route("/admin/outlets/duplicates/restore", methods=["POST"])
def admin_outlet_duplicate_restore():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        first_id = int(request.form.get("first_id", ""))
        second_id = int(request.form.get("second_id", ""))
        db.set_outlet_duplicate_dismissed(first_id, second_id, False)
    except (TypeError, ValueError) as exc:
        flash(str(exc), "danger")
    else:
        flash("Duplicate suggestion restored for review.", "success")
    return redirect(url_for("admin_outlets", show_dismissed="1"))


@app.route("/admin/sales-report")
def admin_sales_report():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    today = datetime.now().date()
    first_of_month = today.replace(day=1)
    start_date = request.args.get("from", first_of_month.isoformat()).strip()
    end_date = request.args.get("to", today.isoformat()).strip()
    try:
        parsed_start = datetime.strptime(start_date, "%Y-%m-%d").date()
        parsed_end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        flash("Choose valid start and end dates.", "danger")
        return redirect(url_for("admin_sales_report"))
    if parsed_start > parsed_end:
        flash("The start date must be on or before the end date.", "danger")
        return redirect(url_for("admin_sales_report", **{"from": start_date, "to": end_date}))

    rep_name = request.args.get("rep", "").strip()
    rep_options = db.get_sales_report_rep_names()
    if rep_name and rep_name not in rep_options:
        flash("That sales representative is not in the sales or visit history.", "danger")
        return redirect(url_for("admin_sales_report", **{"from": start_date, "to": end_date}))
    report = db.get_sales_report(start_date, end_date, rep_name or None)
    return render_template(
        "admin_sales_report.html",
        report=report,
        start_date=start_date,
        end_date=end_date,
        rep_name=rep_name,
        rep_options=rep_options,
    )


@app.route("/admin/finance", methods=["GET", "POST"])
def admin_finance():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    today = datetime.now().date()
    first_of_month = today.replace(day=1)
    if request.method == "POST":
        try:
            payment_method = request.form.get("payment_method", "cash")
            denomination_json, _denomination_total = (
                cashbook._denominations(request.form, "expense_denom_")
                if payment_method == "cash"
                else (None, None)
            )
            db.add_operating_expense(
                request.form.get("spent_on", ""),
                request.form.get("category", ""),
                request.form.get("amount", ""),
                request.form.get("note", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
                payment_method=payment_method,
                denomination_json=denomination_json,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Operating expense recorded.", "success")
        return redirect(url_for(
            "admin_finance",
            **{
                "from": request.form.get("from", first_of_month.isoformat()),
                "to": request.form.get("to", today.isoformat()),
            },
        ))

    start_date = request.args.get("from", first_of_month.isoformat()).strip()
    end_date = request.args.get("to", today.isoformat()).strip()
    try:
        parsed_start = datetime.strptime(start_date, "%Y-%m-%d").date()
        parsed_end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        flash("Choose valid start and end dates.", "danger")
        return redirect(url_for("admin_finance"))
    if parsed_start > parsed_end:
        flash("The start date must be on or before the end date.", "danger")
        return redirect(url_for(
            "admin_finance", **{"from": start_date, "to": end_date}
        ))
    return render_template(
        "admin_finance.html",
        start_date=start_date,
        end_date=end_date,
        report=db.get_finance_report(start_date, end_date),
        interest_summary=capital.get_interest_summary(start_date, end_date),
        expense_categories=db.get_operating_expense_categories(),
        denominations=cashbook.DENOMINATIONS,
    )


@app.route("/admin/daily-file")
def admin_daily_file():
    user = current_staff_user()
    permitted = {"finance.manage", "inventory.manage", "purchases.manage"}
    if not user or not permitted.intersection(user["permissions"]):
        abort(403)

    date_str = (request.args.get("date") or date.today().isoformat()).strip()
    try:
        selected_date = date.fromisoformat(date_str)
    except ValueError:
        selected_date = None
    if selected_date is None or selected_date.isoformat() != date_str:
        return render_template(
            "admin_daily_file.html",
            date_str=date_str,
            today=date.today().isoformat(),
            error="Choose a valid date in YYYY-MM-DD format.",
        ), 400
    if selected_date > date.today():
        return render_template(
            "admin_daily_file.html",
            date_str=date_str,
            today=date.today().isoformat(),
            error="A future date cannot be exported.",
        ), 400
    if request.args.get("download") != "1":
        return render_template(
            "admin_daily_file.html",
            date_str=date_str,
            today=date.today().isoformat(),
            error=None,
        )

    finance_access = "finance.manage" in user["permissions"]
    global_stock_access = (
        user.get("is_legacy_admin")
        or user.get("role_name") in {"owner", "finance"}
    )
    location_ids = (
        None if global_stock_access
        else [location["id"] for location in _staff_stock_locations(user)]
    )
    data = db.get_daily_snapshot_data(date_str, location_ids=location_ids)

    headers = {
        "orders": [
            "Order", "Created", "Sales rep", "Outlet", "Product", "Product ID",
            "Quantity", "Unit price", "Line total", "Invoice total", "Status",
            "Source",
        ],
        "deliveries": [
            "Attempt", "Order", "Date", "Result", "Rep", "Outlet", "Product",
            "Quantity", "Failure reason", "Note", "GPS captured",
        ],
        "payments": [
            "Date", "Order / settlement", "Outlet / supplier", "Amount", "Method", "Reference",
            "Recorded by",
        ],
        "receipts": [
            "Received", "Purchase order", "Supplier", "Supplier invoice",
            "Product", "Product ID", "Quantity", "Expiry", "Location",
        ],
        "stock": [
            "Location", "Product ID", "Product", "Unit", "Balance", "Updated",
        ],
        "requests": [
            "Request", "Supplier", "Type", "Status", "Created by", "Product",
            "Product ID", "Requested quantity",
        ],
        "expenses": [
            "Date", "Category", "Amount", "Payment method", "Note", "Recorded by",
        ],
        "outstanding": [
            "Order", "Outlet", "Created", "Status", "Invoice total", "Paid",
            "Balance",
        ],
    }

    book = Workbook()
    summary = book.active
    summary.title = "Summary"
    summary_rows = [
        ["Daily operations snapshot"],
        ["Selected activity date", date_str],
        ["Generated at", datetime.now().astimezone().isoformat(timespec="seconds")],
        ["Generated by", user.get("display_name") or user.get("username") or ""],
        [
            "Scope",
            "All locations" if global_stock_access else "Assigned stock locations only",
        ],
        [
            "Note",
            "Current stock and outstanding balances are generation-time views, not historical balances.",
        ],
    ]

    def safe_cell(value):
        if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    def add_sheet(title, row_keys, rows, columns, selected=True):
        if not selected:
            return
        sheet = book.create_sheet(title)
        sheet.append(columns)
        for row in rows:
            if isinstance(row, dict):
                values = [row.get(column_key) for column_key in row_keys]
            else:
                values = row
            sheet.append([safe_cell(value) for value in values])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

    sheet_specs = [
        ("Orders", None, data["orders"], headers["orders"], True),
        (
            "Deliveries",
            ("id", "order_id", "created_at", "result", "rep_name", "outlet_name",
             "product_name", "quantity", "failure_reason", "note", "gps_captured"),
            data["deliveries"],
            headers["deliveries"],
            True,
        ),
        (
            "Payments",
            ("paid_on", "order_id", "outlet_name", "amount", "method", "reference",
             "created_by"),
            data["payments"],
            headers["payments"],
            finance_access,
        ),
        (
            "Purchase receipts",
            ("received_at", "order_code", "supplier", "invoice_number",
             "product_name", "product_id", "quantity", "expiry_date",
             "location_name"),
            data["receipts"],
            headers["receipts"],
            True,
        ),
        (
            "Current stock",
            ("location_name", "product_id", "product_name", "unit", "quantity",
             "updated_at"),
            data["stock"],
            headers["stock"],
            True,
        ),
        (
            "Purchase requests",
            ("request_code", "supplier", "kind", "status", "created_by",
             "product_name", "product_id", "quantity"),
            data["requests"],
            headers["requests"],
            True,
        ),
        (
            "Expenses",
            ("spent_on", "category", "amount", "payment_method", "note",
             "created_by"),
            data["expenses"],
            headers["expenses"],
            finance_access,
        ),
        (
            "Outstanding",
            ("id", "outlet_name", "created_at", "status", "total_due", "paid",
             "balance"),
            data["outstanding"],
            headers["outstanding"],
            True,
        ),
    ]
    visible_titles = ["Summary"]
    cashbox_rows = None
    if finance_access:
        cashbook._ensure_schema()
        conn = db.get_db_connection()
        try:
            figures = cashbook._cashbox_figures(conn, date_str)
        finally:
            conn.close()
        cashbox_rows = [
            ["Date", date_str],
            ["Status", figures["row"]["status"] if figures["row"] else "not recorded"],
            ["Opening", figures["opening"]],
            ["Cash in", figures["incoming"]],
            ["Cash out", figures["outgoing"]],
            ["Book closing", figures["book"]],
            ["Counted", figures["counted"]],
            ["Difference", figures["difference"]],
            ["Changed after close", "Yes" if figures["changed_after_close"] else "No"],
        ]
    for title, row_keys, rows, columns, visible in sheet_specs:
        if title == "Outstanding" and cashbox_rows is not None:
            cashbox_sheet = book.create_sheet("Cashbox")
            cashbox_sheet.append(["Item", "Value"])
            for row in cashbox_rows:
                cashbox_sheet.append(row)
            visible_titles.append("Cashbox")
        if not visible:
            continue
        add_sheet(title, row_keys, rows, columns)
        visible_titles.append(title)

    for row in summary_rows:
        summary.append([safe_cell(value) for value in row])
    summary.append(["Included sheets", ", ".join(visible_titles)])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"GTM-{date_str}.xlsx",
    )


@app.route("/admin/expenses/<int:expense_id>/edit", methods=["GET", "POST"])
def admin_expense_edit(expense_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    expense = db.get_operating_expense(expense_id)
    if expense is None:
        abort(404)
    if request.method == "POST":
        try:
            payment_method = request.form.get("payment_method", "cash")
            denomination_json, _denomination_total = (
                cashbook._denominations(request.form, "expense_denom_")
                if payment_method == "cash"
                else (None, None)
            )
            updated = db.update_operating_expense(
                expense_id,
                request.form.get("spent_on", ""),
                request.form.get("category", ""),
                request.form.get("amount", ""),
                request.form.get("note", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
                payment_method=payment_method,
                denomination_json=denomination_json,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_expense_edit", expense_id=expense_id))
        if not updated:
            flash("Operating expense was not found.", "warning")
            return redirect(url_for("admin_finance"))
        flash("Operating expense updated.", "success")
        return redirect(url_for(
            "admin_finance",
            **{
                "from": request.form.get("from", expense["spent_on"]),
                "to": request.form.get("to", expense["spent_on"]),
            },
        ))
    return render_template(
        "admin_expense_edit.html",
        expense=expense,
        start_date=request.args.get("from", expense["spent_on"]),
        end_date=request.args.get("to", expense["spent_on"]),
        expense_categories=db.get_operating_expense_categories(),
        denominations=cashbook.DENOMINATIONS,
    )


@app.route("/admin/expenses/<int:expense_id>/delete", methods=["POST"])
def admin_expense_delete(expense_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    expense = db.delete_operating_expense(
        expense_id,
        actor=session.get("admin_username", ADMIN_USERNAME),
    )
    if expense is None:
        flash("Operating expense was not found.", "warning")
        return redirect(url_for("admin_finance"))
    flash("Operating expense deleted.", "success")
    return redirect(url_for(
        "admin_finance",
        **{
            "from": request.form.get("from", expense["spent_on"]),
            "to": request.form.get("to", expense["spent_on"]),
        },
    ))


def _profit_period(args):
    today = datetime.now().date()
    current_month = today.strftime("%Y-%m")
    mode = (args.get("mode") or "m").strip()
    if mode not in {"m", "mr", "y", "r"}:
        mode = "m"

    def month_start(raw):
        value = (raw or current_month).strip()
        try:
            return datetime.strptime(value, "%Y-%m").date().replace(day=1)
        except ValueError:
            return today.replace(day=1)

    def month_end(start):
        next_month = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
        return next_month - timedelta(days=1)

    if mode == "y":
        year_value = (args.get("y") or str(today.year)).strip()
        if not re.fullmatch(r"\d{4}", year_value) or not (
            1900 <= int(year_value) <= 2100
        ):
            year_value = str(today.year)
        start = datetime.strptime(f"{year_value}-01-01", "%Y-%m-%d").date()
        end = datetime.strptime(f"{year_value}-12-31", "%Y-%m-%d").date()
        return mode, start, end, current_month, year_value, current_month, current_month
    if mode == "r":
        start_value = (args.get("d1") or today.isoformat()).strip()
        end_value = (args.get("d2") or today.isoformat()).strip()
        try:
            start = datetime.strptime(start_value, "%Y-%m-%d").date()
        except ValueError:
            start = today
        try:
            end = datetime.strptime(end_value, "%Y-%m-%d").date()
        except ValueError:
            end = today
        if end < start:
            start, end = end, start
        return mode, start, end, current_month, str(today.year), current_month, current_month
    if mode == "mr":
        first_month = month_start(args.get("m1"))
        last_month = month_start(args.get("m2"))
        if last_month < first_month:
            first_month, last_month = last_month, first_month
        return (
            mode,
            first_month,
            month_end(last_month),
            current_month,
            str(today.year),
            first_month.strftime("%Y-%m"),
            last_month.strftime("%Y-%m"),
        )
    start = month_start(args.get("m"))
    return (
        mode,
        start,
        month_end(start),
        start.strftime("%Y-%m"),
        str(today.year),
        start.strftime("%Y-%m"),
        start.strftime("%Y-%m"),
    )


@app.route("/admin/profit")
def admin_profit():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    mode, start, end, month, year, month_start, month_end = _profit_period(
        request.args
    )
    interest_summary = capital.get_interest_summary(
        start.isoformat(),
        end.isoformat(),
    )
    report = db.get_profit_report(
        start.isoformat(),
        end.isoformat(),
        interest_summary,
    )
    return render_template(
        "admin_profit.html",
        report=report,
        mode=mode,
        month=month,
        year=year,
        month_start=month_start,
        month_end=month_end,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
    )


@app.route("/admin/analysis")
def admin_analysis():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    month = _reporting_month(request.args.get("month")).strftime("%Y-%m")
    sections = ("shops", "visits", "products", "month", "profit", "expenses")
    section = request.args.get("s", "shops").strip()
    if section not in sections:
        section = "shops"
    return render_template(
        "admin_analysis.html",
        report=db.get_sales_analysis(month),
        month=month,
        section=section,
        sections=sections,
    )


def _at_risk_redirect(*, anchor=None):
    values = {}
    if request.form.get("all") == "1":
        values["all"] = "1"
    else:
        day = (request.form.get("day") or "").strip()
        try:
            if datetime.strptime(day, "%Y-%m-%d").date().isoformat() == day:
                values["day"] = day
        except ValueError:
            pass
    target = url_for("admin_at_risk", **values)
    return redirect(f"{target}#{anchor}" if anchor else target)


@app.route("/admin/at-risk")
def admin_at_risk():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    today = datetime.now().date()
    show_all = request.args.get("all") == "1"
    day = (request.args.get("day") or today.isoformat()).strip()
    try:
        parsed_day = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        flash("Choose a valid date.", "danger")
        return redirect(url_for("admin_at_risk"))
    if parsed_day.isoformat() != day:
        flash("Choose a valid date.", "danger")
        return redirect(url_for("admin_at_risk"))
    return render_template(
        "admin_at_risk.html",
        report=db.get_at_risk_report(day, show_all=show_all),
        day=day,
        show_all=show_all,
    )


@app.route("/admin/at-risk/mark", methods=["POST"])
def admin_at_risk_mark():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    order_id = request.form.get("order_id", type=int)
    if order_id is None:
        flash("Choose a valid order.", "danger")
        return _at_risk_redirect()
    try:
        db.mark_at_risk_order(
            order_id, actor=session.get("admin_username", ADMIN_USERNAME)
        )
    except ValueError as exc:
        flash(str(exc), "warning")
    else:
        flash("Order risk marked as handled.", "success")
    return _at_risk_redirect()


@app.route("/admin/at-risk/unmark", methods=["POST"])
def admin_at_risk_unmark():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    order_id = request.form.get("order_id", type=int)
    if order_id is None:
        flash("Choose a valid order.", "danger")
        return _at_risk_redirect()
    db.unmark_at_risk_order(order_id)
    flash("Order risk marked for review again.", "success")
    return _at_risk_redirect()


@app.route("/admin/at-risk/review/mark", methods=["POST"])
def admin_at_risk_review_mark():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    product_pk = request.form.get("product_pk", type=int)
    generation = request.form.get("generation", type=int)
    if product_pk is None or generation is None:
        flash("Choose a valid product.", "danger")
        return _at_risk_redirect(anchor="price-review")
    try:
        db.mark_price_review(
            product_pk,
            generation,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "warning")
    else:
        flash("Product price review marked as handled.", "success")
    return _at_risk_redirect(anchor="price-review")


@app.route("/admin/at-risk/review/unmark", methods=["POST"])
def admin_at_risk_review_unmark():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    product_pk = request.form.get("product_pk", type=int)
    generation = request.form.get("generation", type=int)
    if product_pk is None or generation is None:
        flash("Choose a valid product.", "danger")
        return _at_risk_redirect(anchor="price-review")
    db.unmark_price_review(product_pk, generation)
    flash("Product price review reopened.", "success")
    return _at_risk_redirect(anchor="price-review")


def _reporting_month(raw_month):
    month = (raw_month or datetime.now().strftime("%Y-%m")).strip()
    try:
        return datetime.strptime(month, "%Y-%m").date().replace(day=1)
    except ValueError:
        return datetime.now().date().replace(day=1)


@app.route("/admin/insights")
def admin_insights():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    month_start = _reporting_month(request.args.get("month"))
    next_month = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    end_date = (next_month - timedelta(days=1)).isoformat()
    start_date = month_start.isoformat()
    report = db.get_finance_report(start_date, end_date)
    receivables = db.get_receivables_report()
    return render_template(
        "admin_insights.html",
        month=month_start.strftime("%Y-%m"),
        report=report,
        credit_rows=receivables["orders"][:100],
        credit_total=receivables["summary"]["outstanding_total"],
    )


@app.route("/admin/ask")
def admin_ask():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    today = datetime.now().date()
    question = (request.args.get("q") or "").strip()
    product_pk = request.args.get("product_pk", type=int)
    answer = None

    if question == "today_sales":
        totals = db.get_sales_report(today.isoformat(), today.isoformat())["totals"]
        answer = {
            "title": "Today's sales",
            "lines": [
                f"Submitted orders: {totals['order_count']} · "
                f"{totals['submitted_sales']:,.2f} Ks",
                f"Fulfilled orders: {totals['fulfilled_count']} · "
                f"{totals['fulfilled_sales']:,.2f} Ks",
                f"Pending orders: {totals['pending_count']} · "
                f"Cancelled orders: {totals['cancelled_count']}",
            ],
            "links": [("admin_sales_report", "Open sales report")],
        }
    elif question in {"month_profit", "month_expenses"}:
        month_start = today.replace(day=1)
        report = db.get_finance_report(month_start.isoformat(), today.isoformat())
        if question == "month_profit":
            answer = {
                "title": "Month-to-date estimated margin",
                "lines": [
                    f"Delivered sales: {report['total_sales']:,.2f} Ks",
                    f"Estimated margin: {report['estimated_margin']:,.2f} Ks",
                    f"Operating expenses: {report['expense_total']:,.2f} Ks",
                    f"Estimated after expenses: "
                    f"{report['estimated_after_expenses']:,.2f} Ks",
                    f"Sales missing cost data: "
                    f"{report['missing_cost_sales']:,.2f} Ks",
                ],
                "links": [("admin_finance", "Review finance details")],
                "notice": (
                    "Margin uses current Actual Base and Risk %, so it is an "
                    "estimate rather than historical cost accounting."
                ),
            }
        else:
            answer = {
                "title": "Month-to-date operating expenses",
                "lines": [
                    f"Total recorded expenses: {report['expense_total']:,.2f} Ks",
                    f"Expense records: {len(report['expenses'])}",
                ],
                "links": [("admin_finance", "Review expenses")],
            }
    elif question in {"credit_out", "oldest_debt"}:
        receivables = db.get_receivables_report(today.isoformat())
        if question == "credit_out":
            answer = {
                "title": "Outstanding delivered invoices",
                "lines": [
                    f"Balance due: "
                    f"{receivables['summary']['outstanding_total']:,.2f} Ks",
                    f"Open invoices: {receivables['summary']['invoice_count']}",
                ],
                "links": [("admin_receivables", "Review receivables")],
            }
        else:
            oldest = max(
                receivables["orders"],
                key=lambda order: (order["days_since_order"], order["balance_due"]),
                default=None,
            )
            answer = {
                "title": "Oldest outstanding invoice",
                "lines": (
                    [
                        f"{oldest['outlet_name']} · invoice #{oldest['id']}",
                        f"Date: {oldest['created_at'][:10]} · "
                        f"Balance: {oldest['balance_due']:,.2f} Ks · "
                        f"{oldest['days_since_order']} days old",
                    ]
                    if oldest
                    else ["There are no outstanding delivered invoices."]
                ),
                "links": [("admin_receivables", "Review receivables")],
            }
    elif question == "pending_checks":
        pending = db.get_pending_review_summary()
        purchase_reviews = pending["purchase_orders"]
        return_reviews = pending["returns"]
        handovers = pending["handovers"]
        total_pending = (
            purchase_reviews["count"]
            + return_reviews["count"]
            + handovers["count"]
        )
        lines = [
            f"Fully received purchase orders awaiting review: {purchase_reviews['count']}",
            f"Product returns awaiting finance check: {return_reviews['count']}",
            f"Delivery cash handovers awaiting verification: {handovers['count']}",
        ]
        lines.extend(
            f"{item['order_code']} · {item['supplier']} · received {item['order_date']}"
            for item in purchase_reviews["items"]
        )
        lines.extend(
            f"Return RET-{item['id']} · {item['product_id']} · {item['product_name']}"
            for item in return_reviews["items"]
        )
        lines.extend(
            f"Handover #{item['id']} · {item['code']} ({item['name']}) · "
            f"{item['handover_date']} · {float(item['declared_cash']):,.2f} Ks"
            for item in handovers["items"]
        )
        answer = {
            "title": "Items awaiting review",
            "lines": (
                lines
                if total_pending
                else ["No purchase reviews, return checks, or cash handovers are pending."]
            ),
            "links": [],
        }
    elif question == "money_flow":
        flow = cashbook.get_money_flow(today.isoformat())
        answer = {
            "title": "Today's money in and out",
            "lines": [
                f"{group.title()} · in {flow[group]['in']:,.2f} Ks · "
                f"out {flow[group]['out']:,.2f} Ks"
                for group in cashbook.MONEY_GROUPS
            ],
            "links": [("cashbook.money_page", "Open money book")],
        }
    elif question == "risk_list":
        risk = db.get_at_risk_report(show_all=True)
        answer = {
            "title": "Open orders affected by rising costs",
            "lines": (
                [
                    f"Order #{order['order_id']} · {order['outlet_name']} · "
                    f"{len(order['lines'])} affected product line(s) · "
                    f"estimated exposure {order['exposure']:,.2f} Ks"
                    for order in risk["orders"][:10]
                ]
                if risk["orders"]
                else ["No open orders currently meet the at-risk criteria."]
            ),
            "links": [("admin_at_risk", "Open at-risk review")],
        }
    elif question == "quiet_outlets":
        outlets = db.get_quiet_outlets(today.isoformat())
        answer = {
            "title": "Outlets without a recent order",
            "lines": (
                [
                    f"{outlet['name']} · last order {outlet['last_order_date']} "
                    f"({outlet['days_since_last_order']} days ago)"
                    for outlet in outlets
                ]
                if outlets
                else ["No registered outlet with an order is 30 or more days quiet."]
            ),
            "links": [],
        }
    elif question == "to_buy":
        shortages = [
            item for item in db.get_demand_buy_list()
            if float(item["need"] or 0) > 0
        ]
        shortages.sort(
            key=lambda item: (-float(item["need"]), item["product_name"].casefold())
        )
        answer = {
            "title": "Additional stock indicated by open orders",
            "lines": (
                [
                    f"{item['product_id']} · {item['product_name']} — "
                    f"need {float(item['need']):g} {item['unit'] or 'units'} "
                    f"(on hand {float(item['on_hand']):g}, "
                    f"already on order {float(item['on_order']):g})"
                    for item in shortages[:10]
                ]
                if shortages
                else ["Current open-order demand is covered by stock and incoming purchase requests."]
            ),
            "links": [],
            "notice": "This is a demand estimate from open orders, stock balances, and open purchase requests.",
        }
    elif question in {
        "market_compare", "cost_endurance", "price_guide", "cheap_supplier"
    }:
        product = db.get_product(product_pk, include_internal=True) if product_pk else None
        if product is None:
            answer = {
                "title": "Product insight",
                "lines": ["Choose a product first to see its cost and market-price context."],
                "links": [],
            }
        else:
            retail = float(product["Retail"] or 0)
            wholesale = float(product["Wholesale"] or 0)
            actual_base = product["Actual Base"]
            actual_base = float(actual_base) if actual_base is not None else None
            base_price = float(product["Base Price"] or 0)
            market_prices = db.get_latest_product_market_prices(product_pk)
            buy_market = market_prices.get("buy")
            sell_market = market_prices.get("sell")
            product_label = f"{product['Product ID']} · {product['Product Name']}"

            def market_line(label, note):
                if not note:
                    return f"No observed market {label} price is recorded."
                age = None
                try:
                    age = (today - date.fromisoformat(note["observed_on"])).days
                except ValueError:
                    pass
                stale = " · older than 30 days; verify before relying on it" if age is not None and age > 30 else ""
                source = f" · {note['source']}" if note["source"] else ""
                return (
                    f"Observed market {label}: {note['price']:,.2f} Ks "
                    f"({note['market'] or 'unspecified market'} · {note['observed_on']}"
                    f"{source}{stale})"
                )

            if question == "market_compare":
                lines = [product_label, f"Current list prices: retail {retail:,.2f} Ks · wholesale {wholesale:,.2f} Ks."]
                if sell_market:
                    difference = retail - float(sell_market["price"])
                    comparison = (
                        f"Retail is {abs(difference):,.2f} Ks above the observed market."
                        if difference > 0
                        else f"Retail is {abs(difference):,.2f} Ks below or equal to the observed market."
                    )
                    lines.extend([market_line("sell", sell_market), comparison])
                else:
                    lines.append(market_line("sell", sell_market))
                lines.append(market_line("buy", buy_market))
                if buy_market and actual_base is not None:
                    buy_difference = float(buy_market["price"]) - actual_base
                    lines.append(
                        f"Observed buy price is {abs(buy_difference):,.2f} Ks "
                        f"{'above' if buy_difference > 0 else 'below or equal to'} current Actual Base."
                    )
                answer = {
                    "title": "Product market comparison",
                    "lines": lines,
                    "links": [],
                    "notice": "Market notes are manually entered observations, not live feeds.",
                }
            elif question == "cost_endurance":
                if actual_base is None:
                    lines = [product_label, "Actual Base is not recorded, so cost endurance cannot be calculated."]
                else:
                    buffer = base_price - actual_base
                    buffer_percent = (buffer / base_price * 100) if base_price else 0
                    room = retail - actual_base
                    lines = [
                        product_label,
                        f"Current Actual Base: {actual_base:,.2f} Ks.",
                        f"Base Price: {base_price:,.2f} Ks · difference from Actual Base: {buffer:,.2f} Ks ({buffer_percent:.1f}%).",
                        (
                            f"Current retail is {room:,.2f} Ks above Actual Base."
                            if room >= 0
                            else f"Current retail is {abs(room):,.2f} Ks below Actual Base."
                        ),
                        market_line("buy", buy_market),
                    ]
                answer = {
                    "title": "Product cost context",
                    "lines": lines,
                    "links": [],
                    "notice": "This is a current-cost snapshot; historical cost changes may affect actual margins.",
                }
            elif question == "cheap_supplier":
                supplier_rows = db.get_cheapest_supplier_history(product_pk)
                lines = [product_label]
                if supplier_rows:
                    lines.extend(
                        f"{row['supplier']} · lowest recorded unit cost "
                        f"{float(row['lowest_unit_cost']):,.2f} Ks · "
                        f"{row['purchase_count']} purchase order(s)"
                        for row in supplier_rows
                    )
                else:
                    lines.append("No non-cancelled purchase-order cost history is recorded for this product.")
                lines.append(market_line("buy", buy_market))
                answer = {
                    "title": "Supplier purchase history",
                    "lines": lines,
                    "links": [],
                    "notice": "Recorded historical costs are not a current supplier quote.",
                }
            else:
                if actual_base is None or retail <= 0:
                    lines = [product_label, "A positive retail price and recorded Actual Base are required for margin context."]
                else:
                    current_margin = (retail - actual_base) / retail
                    lines = [
                        product_label,
                        f"Current retail: {retail:,.2f} Ks · Actual Base: {actual_base:,.2f} Ks.",
                        f"Indicative gross margin at current retail: {current_margin * 100:.1f}%.",
                    ]
                    if buy_market and current_margin < 1:
                        candidate = float(buy_market["price"]) / (1 - current_margin)
                        lines.append(
                            f"At the same margin rate, a selling price based on the observed buy price would be about {candidate:,.2f} Ks."
                        )
                    if sell_market:
                        market_sell = float(sell_market["price"])
                        market_margin = (
                            (market_sell - actual_base) / market_sell * 100
                            if market_sell > 0 else 0
                        )
                        lines.append(
                            f"Observed market selling price: {market_sell:,.2f} Ks · indicative margin at current Actual Base: {market_margin:.1f}%."
                        )
                    lines.append(market_line("buy", buy_market))
                answer = {
                    "title": "Indicative price context",
                    "lines": lines,
                    "links": [],
                    "notice": "These calculations are informational only and never update the catalog price.",
                }

    return render_template(
        "admin_ask.html",
        question=question,
        answer=answer,
        products=db.get_all_products(catalog_only=True),
        selected_product_pk=product_pk,
    )


@app.route("/admin/receivables")
def admin_receivables():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    as_of = request.args.get("as_of", "").strip() or datetime.now().date().isoformat()
    try:
        receivables = db.get_receivables_report(as_of)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_receivables"))
    return render_template(
        "admin_receivables.html",
        receivables=receivables,
        today=datetime.now().date().isoformat(),
    )


@app.route(
    "/admin/receivables/<int:order_id>/payments", methods=["POST"]
)
def admin_receivable_payment_add(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_order_payment(
            order_id,
            request.form.get("amount", ""),
            request.form.get("paid_on", ""),
            request.form.get("method", "cash"),
            request.form.get("reference", ""),
            request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            require_fulfilled=True,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Customer collection recorded.", "success")
    return redirect(url_for("admin_receivables"))


@app.route(
    "/admin/receivables/<int:order_id>/due-date", methods=["POST"]
)
def admin_receivable_due_date_set(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.set_receivable_due_date(order_id, request.form.get("due_date", ""))
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Invoice due date updated.", "success")
    return redirect(url_for("admin_receivables"))


@app.route(
    "/admin/receivables/<int:order_id>/promises", methods=["POST"]
)
def admin_receivable_promise_add(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_order_payment_promise(
            order_id,
            request.form.get("promised_on", ""),
            request.form.get("amount", ""),
            request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Payment promise recorded.", "success")
    return redirect(url_for("admin_receivables"))


@app.route(
    "/admin/receivables/<int:order_id>/reminders", methods=["POST"]
)
def admin_receivable_reminder_add(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_order_collection_reminder(
            order_id,
            request.form.get("reminded_on", ""),
            request.form.get("method", "phone"),
            request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Collection reminder logged.", "success")
    return redirect(url_for("admin_receivables"))


@app.route("/admin/tax")
def admin_tax():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    month_start = _reporting_month(request.args.get("month"))
    next_month = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    start_date = month_start.isoformat()
    end_date = (next_month - timedelta(days=1)).isoformat()
    conn = db.get_db_connection()
    try:
        setting = conn.execute(
            "SELECT setting_value FROM business_settings WHERE setting_key = 'tax_rate'"
        ).fetchone()
        rate = float(setting["setting_value"]) if setting else 5.0
    finally:
        conn.close()
    report = db.get_sales_report(start_date, end_date)
    daily = [
        {
            "day": row["day"],
            "sales": float(row["fulfilled_sales"] or 0),
            "tax": float(row["fulfilled_sales"] or 0) * rate / 100,
        }
        for row in report["daily"]
        if float(row["fulfilled_sales"] or 0) > 0
    ]
    sales_total = float(report["totals"]["fulfilled_sales"] or 0)
    return render_template(
        "admin_tax.html",
        month=month_start.strftime("%Y-%m"),
        rate=rate,
        rows=daily,
        sales_total=sales_total,
        tax_total=sales_total * rate / 100,
    )


@app.route("/admin/tax/rate", methods=["POST"])
def admin_tax_rate():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        rate = float((request.form.get("rate") or "").replace(",", ""))
    except ValueError:
        flash("Enter a valid tax rate.", "danger")
        return redirect(url_for("admin_tax", month=request.form.get("month", "")))
    if not math.isfinite(rate) or not 0 <= rate <= 100:
        flash("Tax rate must be between 0 and 100 percent.", "danger")
        return redirect(url_for("admin_tax", month=request.form.get("month", "")))
    conn = db.get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO business_settings (setting_key, setting_value, updated_by)
            VALUES ('tax_rate', ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value = excluded.setting_value,
                updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (str(rate), session.get("admin_username", ADMIN_USERNAME)),
        )
        conn.commit()
    finally:
        conn.close()
    flash("Tax rate saved. Tax totals are estimates, not filing advice.", "success")
    return redirect(url_for("admin_tax", month=request.form.get("month", "")))


@app.route("/admin/business-profile", methods=["GET", "POST"])
def admin_business_profile():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        try:
            db.save_business_profile(
                {
                    "name": request.form.get("name", ""),
                    "address": request.form.get("address", ""),
                    "phones": request.form.get("phones", ""),
                    "pay_unpaid": request.form.get("pay_unpaid", ""),
                    "thanks": request.form.get("thanks", ""),
                },
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Business profile saved.", "success")
            return redirect(url_for("admin_business_profile"))
    return render_template(
        "admin_business_profile.html",
        profile=db.get_business_profile(),
    )


@app.route("/admin/theme", methods=["GET", "POST"])
def admin_theme():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    staff_user = current_staff_user()
    if not _can_manage_owner_accounts(staff_user):
        abort(403)

    if request.method == "POST":
        try:
            db.save_ui_theme(
                request.form.get("theme", ""),
                actor=staff_user["username"],
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Theme saved for the whole workspace.", "success")
        return redirect(url_for("admin_theme"))

    return render_template(
        "admin_theme.html",
        themes=db.THEME_PRESETS,
        selected_theme=db.get_ui_theme()["id"],
    )


@app.route("/admin/market-prices", methods=["GET", "POST"])
def admin_market_prices():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        try:
            db.add_market_price_note(
                request.form.get("product_pk", ""),
                request.form.get("market", ""),
                request.form.get("kind", ""),
                request.form.get("price", ""),
                request.form.get("observed_on", ""),
                request.form.get("source", ""),
                request.form.get("note", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as error:
            flash(str(error), "danger")
        else:
            flash("Market price note saved.", "success")
        return redirect(url_for("admin_market_prices"))
    products = db.get_all_products()
    return render_template(
        "admin_market_prices.html",
        products=products,
        notes=db.get_market_price_notes(),
        today=datetime.now().date().isoformat(),
    )


@app.route("/admin/market-prices/<int:note_id>/delete", methods=["POST"])
def admin_market_price_delete(note_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not db.delete_market_price_note(note_id):
        abort(404)
    flash("Market price note deleted.", "success")
    return redirect(url_for("admin_market_prices"))


@app.route("/admin/leader-prices")
def admin_leader_prices():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    enabled = db.get_leader_prices_enabled()
    can_toggle = has_staff_permission("leader_prices.toggle")
    if not enabled and not can_toggle:
        abort(403)

    search = request.args.get("q", "").strip()[:100]
    category = request.args.get("category", "").strip()[:100]
    products, categories = db.get_leader_price_products(search, category)
    for product in products:
        for field in ("retail", "wholesale"):
            price = float(product[field] or 0)
            base = float(product["base_price"] or 0)
            product[f"{field}_margin"] = (
                (price - base) / price * 100 if price > 0 else None
            )
    return render_template(
        "admin_leader_prices.html",
        products=products,
        categories=categories,
        search=search,
        selected_category=category,
        enabled=enabled,
        can_toggle=can_toggle,
    )


@app.route("/admin/leader-prices/toggle", methods=["POST"])
def admin_leader_prices_toggle():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    enabled = request.form.get("enabled") == "on"
    db.set_leader_prices_enabled(
        enabled,
        actor=session.get("admin_username", ADMIN_USERNAME),
    )
    flash(
        "Leader-price access enabled." if enabled else "Leader-price access disabled.",
        "success",
    )
    return redirect(url_for("admin_leader_prices"))


@app.route("/admin/announcements", methods=["GET", "POST"])
def admin_announcements():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        try:
            db.create_team_announcement(
                request.form.get("title", ""),
                request.form.get("body", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Announcement published to the sales team.", "success")
        return redirect(url_for("admin_announcements"))
    return render_template(
        "admin_announcements.html",
        announcements=db.get_team_announcements(),
    )


@app.route("/admin/announcements/feed")
def admin_announcement_feed():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    user = current_staff_user()
    if not user or not user.get("id") or user.get("role_name") == "owner":
        return redirect(url_for("admin_announcements"))
    try:
        db.mark_team_announcements_read(user["id"])
        announcements = db.get_team_announcements_for_staff(user["id"])
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin"))
    return render_template(
        "admin_announcement_feed.html",
        announcements=announcements,
    )


@app.route("/admin/chat", methods=["GET", "POST"])
def admin_chat():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        try:
            group_id = db.create_chat_group(
                request.form.get("name", ""),
                request.form.getlist("rep_ids"),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Team chat group created.", "success")
            return redirect(url_for("admin_chat_group", group_id=group_id))
    return render_template(
        "admin_chat.html",
        groups=db.get_chat_groups(),
        reps=db.get_chat_reps(),
    )


@app.route("/admin/chat/<int:group_id>", methods=["GET", "POST"])
def admin_chat_group(group_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    group, members, messages = db.get_chat_group(group_id)
    if group is None:
        abort(404)
    if request.method == "POST":
        try:
            db.add_chat_message(
                group_id,
                request.form.get("body", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Message sent to the team.", "success")
        return redirect(url_for("admin_chat_group", group_id=group_id))
    member_ids = {member["id"] for member in members}
    available_reps = [
        rep for rep in db.get_chat_reps() if rep["id"] not in member_ids
    ]
    return render_template(
        "admin_chat_group.html",
        group=group,
        members=members,
        messages=messages,
        available_reps=available_reps,
    )


@app.route("/admin/chat/<int:group_id>/members/add", methods=["POST"])
def admin_chat_member_add(group_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        rep_id = int(request.form.get("rep_id", ""))
        db.add_chat_group_member(
            group_id,
            rep_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Choose a valid sales rep.", "danger")
    else:
        flash("Sales rep added to chat group.", "success")
    return redirect(url_for("admin_chat_group", group_id=group_id))


@app.route("/admin/chat/<int:group_id>/members/<int:rep_id>/remove", methods=["POST"])
def admin_chat_member_remove(group_id, rep_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.remove_chat_group_member(group_id, rep_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Sales rep removed from chat group.", "success")
    return redirect(url_for("admin_chat_group", group_id=group_id))


@app.route("/admin/announcements/<int:announcement_id>/pin", methods=["POST"])
def admin_announcement_pin(announcement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    wanted = request.form.get("want")
    if wanted not in {"0", "1"}:
        abort(400)
    try:
        db.set_team_announcement_pinned(announcement_id, wanted == "1")
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Announcement pin updated.", "success")
    return redirect(url_for("admin_announcements"))


@app.route("/admin/announcements/<int:announcement_id>/delete", methods=["POST"])
def admin_announcement_delete(announcement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.delete_team_announcement(announcement_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Announcement deleted.", "success")
    return redirect(url_for("admin_announcements"))


@app.route("/admin/attendance")
def admin_attendance():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    selected_date = request.args.get(
        "date", datetime.now().date().isoformat()
    ).strip()
    try:
        parsed_date = datetime.strptime(selected_date, "%Y-%m-%d").date()
    except ValueError:
        flash("Date must use YYYY-MM-DD format.", "danger")
        return redirect(url_for("admin_attendance"))
    if parsed_date.isoformat() != selected_date:
        flash("Date must use YYYY-MM-DD format.", "danger")
        return redirect(url_for("admin_attendance"))
    roster = db.get_rep_attendance_roster(selected_date)
    return render_template(
        "admin_attendance.html",
        selected_date=selected_date,
        roster=roster,
        checked_in=sum(bool(rep["checked_in_at"]) for rep in roster),
        holidays=db.get_rep_attendance_holidays(),
        selected_holiday=db.get_rep_attendance_holiday(selected_date),
        notes=db.get_rep_attendance_notes(selected_date),
        attendance_settings=db.get_attendance_settings(),
        can_manage_attendance=_can_manage_owner_accounts(current_staff_user()),
    )


def _attendance_admin_redirect():
    selected_date = (request.form.get("date") or "").strip()
    try:
        parsed_date = datetime.strptime(selected_date, "%Y-%m-%d").date()
    except ValueError:
        flash("Date must use YYYY-MM-DD format.", "danger")
        return redirect(url_for("admin_attendance"))
    if parsed_date.isoformat() != selected_date:
        flash("Date must use YYYY-MM-DD format.", "danger")
        return redirect(url_for("admin_attendance"))
    return redirect(url_for("admin_attendance", date=selected_date))


def _require_attendance_owner():
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)


@app.route("/admin/attendance/settings", methods=["GET", "POST"])
def admin_attendance_settings():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    if request.method == "POST":
        try:
            db.save_attendance_settings(
                request.form.get("start", ""),
                request.form.get("end", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Attendance office hours saved.", "success")
        return redirect(url_for("admin_attendance_settings"))
    return render_template(
        "admin_attendance_settings.html",
        settings=db.get_attendance_settings(),
    )


@app.route("/admin/attendance/holidays", methods=["POST"])
def admin_attendance_holiday_add():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    try:
        db.add_rep_attendance_holiday(
            request.form.get("work_date", ""),
            request.form.get("name", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Attendance holiday added.", "success")
    return _attendance_admin_redirect()


@app.route("/admin/attendance/holidays/<int:holiday_id>/delete", methods=["POST"])
def admin_attendance_holiday_delete(holiday_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    if db.delete_rep_attendance_holiday(holiday_id):
        flash("Attendance holiday removed.", "success")
    else:
        flash("Attendance holiday was not found.", "warning")
    return _attendance_admin_redirect()


@app.route("/admin/attendance/notes", methods=["POST"])
def admin_attendance_note_add():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    rep_id = request.form.get("rep_id", type=int)
    if rep_id is None:
        flash("Choose a valid sales rep.", "danger")
        return _attendance_admin_redirect()
    try:
        db.add_rep_attendance_note(
            rep_id,
            request.form.get("date", ""),
            request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Attendance note recorded.", "success")
    return _attendance_admin_redirect()


@app.route("/admin/attendance/notes/<int:note_id>/edit", methods=["POST"])
def admin_attendance_note_edit(note_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    try:
        db.update_rep_attendance_note(
            note_id, request.form.get("note", "")
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Attendance note updated.", "success")
    return _attendance_admin_redirect()


@app.route("/admin/attendance/notes/<int:note_id>/delete", methods=["POST"])
def admin_attendance_note_delete(note_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_attendance_owner()
    if db.delete_rep_attendance_note(note_id):
        flash("Attendance note deleted.", "success")
    else:
        flash("Attendance note was not found.", "warning")
    return _attendance_admin_redirect()


_AUDIT_SOURCES = {
    "catalog": ("Catalog", "activity_log"),
    "order_edit": ("Order edit", "order_edit_log"),
    "stock": ("Stock", "stock_movements"),
    "finance": ("Finance", "finance_audit_log"),
}


@app.route("/admin/audit")
def admin_audit():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)

    start_date = (request.args.get("from") or "").strip()
    end_date = (request.args.get("to") or "").strip()
    for label, value in (("from", start_date), ("to", end_date)):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                flash(f"The {label} date must use YYYY-MM-DD format.", "danger")
                return redirect(url_for("admin_audit"))
    selected_source = (request.args.get("source") or "").strip()
    if selected_source and selected_source not in _AUDIT_SOURCES:
        selected_source = ""
    handled_filter = (request.args.get("handled") or "pending").strip()
    if handled_filter not in {"pending", "handled", "all"}:
        handled_filter = "pending"

    cashbook._ensure_schema()
    conn = db.get_db_connection()
    try:
        reviewed = {
            (row["source"], row["source_id"]): row
            for row in conn.execute(
                "SELECT source, source_id, handled_by, handled_at "
                "FROM audit_review_state"
            ).fetchall()
        }
        source_queries = {
            "catalog": """
                SELECT id, event_type AS event, product_id AS subject,
                       generation, product_name, details, '' AS actor, created_at
                FROM activity_log
            """,
            "order_edit": """
                SELECT id, 'order_edit' AS event,
                       CAST(order_id AS TEXT) AS subject, 1 AS generation,
                       '' AS product_name, 'Order details or pricing were edited.' AS details,
                       actor, created_at
                FROM order_edit_log
            """,
            "stock": """
                SELECT id, movement_type AS event, product_id AS subject,
                       generation, product_name,
                       TRIM(COALESCE(reference, '') || ' ' || COALESCE(note, '')) ||
                           ' · delta ' || CAST(delta AS TEXT) AS details,
                       created_by AS actor, created_at
                FROM stock_movements
            """,
            "finance": """
                SELECT id, event_type AS event, '' AS subject, 1 AS generation,
                       '' AS product_name, details, actor, created_at
                FROM finance_audit_log
            """,
        }
        rows = []
        sources = [selected_source] if selected_source else list(_AUDIT_SOURCES)
        date_conditions = []
        date_params = []
        if start_date:
            date_conditions.append("date(created_at) >= ?")
            date_params.append(start_date)
        if end_date:
            date_conditions.append("date(created_at) <= ?")
            date_params.append(end_date)
        date_clause = (
            " WHERE " + " AND ".join(date_conditions) if date_conditions else ""
        )
        for source in sources:
            query_rows = conn.execute(
                source_queries[source] + date_clause + " ORDER BY created_at DESC LIMIT 300",
                date_params,
            ).fetchall()
            label = _AUDIT_SOURCES[source][0]
            for row in query_rows:
                review = reviewed.get((source, row["id"]))
                if handled_filter == "pending" and review:
                    continue
                if handled_filter == "handled" and not review:
                    continue
                rows.append(
                    {
                        **dict(row),
                        "source": source,
                        "source_label": label,
                        "handled_by": review["handled_by"] if review else "",
                        "handled_at": review["handled_at"] if review else "",
                    }
                )
        rows.sort(key=lambda row: row["created_at"] or "", reverse=True)
    finally:
        conn.close()
    return render_template(
        "admin_audit.html",
        rows=rows[:500],
        start_date=start_date,
        end_date=end_date,
        selected_source=selected_source,
        handled_filter=handled_filter,
        sources=_AUDIT_SOURCES,
    )


@app.route(
    "/admin/audit/<source>/<int:record_id>/handled", methods=["POST"]
)
def admin_audit_handled(source, record_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    source_info = _AUDIT_SOURCES.get(source)
    if source_info is None:
        abort(404)
    cashbook._ensure_schema()
    conn = db.get_db_connection()
    try:
        table_name = source_info[1]
        if conn.execute(
            f"SELECT 1 FROM {table_name} WHERE id = ?", (record_id,)
        ).fetchone() is None:
            abort(404)
        user = current_staff_user()
        actor = (user["display_name"] or user["username"])[:120]
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO audit_review_state (source, source_id, handled_by)
            VALUES (?, ?, ?)
            """,
            (source, record_id, actor),
        )
        conn.commit()
    finally:
        conn.close()
    flash(
        "Audit item marked handled." if cursor.rowcount else "Audit item was already handled.",
        "success",
    )
    return redirect(
        url_for(
            "admin_audit",
            handled=request.form.get("handled", "pending"),
            source=request.form.get("source_filter", ""),
            **{
                "from": request.form.get("from", ""),
                "to": request.form.get("to", ""),
            },
        )
    )


@app.route("/admin/notifications")
def admin_notifications():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    user = current_staff_user()
    permissions = user["permissions"]
    is_owner = _can_manage_owner_accounts(user)
    alerts = []
    order_edits = []
    show_order_edits = "orders.manage" in permissions
    show_audit = is_owner
    show_finance = "finance.manage" in permissions

    conn = db.get_db_connection()
    try:
        if show_order_edits:
            edits = conn.execute(
                """
                SELECT e.id, e.order_id, e.actor, e.before_json, e.after_json,
                       e.created_at, o.outlet_name, o.rep_name
                FROM order_edit_log e
                JOIN orders o ON o.id = e.order_id
                ORDER BY e.id DESC
                LIMIT 100
                """
            ).fetchall()
            for edit in edits:
                try:
                    before = json.loads(edit["before_json"])
                    after = json.loads(edit["after_json"])
                except (TypeError, ValueError):
                    summary = "Order details were updated."
                else:
                    changed = []
                    if before.get("invoice_discount") != after.get("invoice_discount"):
                        changed.append("Invoice discount updated")
                    before_items = {
                        item["id"]: item for item in before.get("items", [])
                        if isinstance(item, dict) and "id" in item
                    }
                    after_items = {
                        item["id"]: item for item in after.get("items", [])
                        if isinstance(item, dict) and "id" in item
                    }
                    if before_items != after_items:
                        changed.append("Line quantities or pricing updated")
                    summary = "; ".join(changed) or "Order details were updated."
                order_edits.append({**dict(edit), "summary": summary})
            if order_edits:
                staff_key = (
                    "legacy-owner"
                    if user["is_legacy_admin"]
                    else f"staff:{user['id']}"
                )
                db.mark_staff_order_edits_seen(
                    staff_key, max(edit["id"] for edit in order_edits)
                )
    finally:
        conn.close()

    if "deliveries.manage" in permissions:
        gps_mismatches = db.get_delivery_gps_mismatches()
        if gps_mismatches:
            alerts.append({
                "title": "Delivery GPS review",
                "text": f"{len(gps_mismatches)} delivered GPS discrepancy "
                        f"{'needs' if len(gps_mismatches) == 1 else 'need'} review.",
                "href": url_for("admin_delivery_gps_review"),
            })

    if show_finance:
        cashbook._ensure_schema()
        conn = db.get_db_connection()
        try:
            cash_count = conn.execute(
                """
                SELECT cash_date, difference
                FROM cashbox_days
                WHERE counted IS NOT NULL AND difference IS NOT NULL
                ORDER BY cash_date DESC
                LIMIT 1
                """
            ).fetchone()
        finally:
            conn.close()
        if cash_count and abs(float(cash_count["difference"] or 0)) > 0.5:
            alerts.append({
                "title": "Cashbox discrepancy",
                "text": f"Cash count for {cash_count['cash_date']} differs from "
                        f"the book by {abs(float(cash_count['difference'])):,.2f}.",
                "href": url_for(
                    "cashbook.cashbox_day", cash_date=cash_count["cash_date"]
                ),
            })

    if is_owner:
        conn = db.get_db_connection()
        try:
            pending_audit = 0
            for source, source_info in _AUDIT_SOURCES.items():
                table_name = source_info[1]
                pending_audit += conn.execute(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM {table_name} source_row
                    LEFT JOIN audit_review_state review
                      ON review.source = ? AND review.source_id = source_row.id
                    WHERE review.source_id IS NULL
                    """,
                    (source,),
                ).fetchone()["count"]
        finally:
            conn.close()
        if pending_audit:
            alerts.append({
                "title": "Audit review",
                "text": f"{pending_audit} audit "
                        f"{'entry needs' if pending_audit == 1 else 'entries need'} review.",
                "href": url_for("admin_audit"),
            })

        regular_backups = [
            backup for backup in _managed_backup_files() if not backup["safety"]
        ]
        latest_backup = regular_backups[0] if regular_backups else None
        if (
            latest_backup is None
            or (datetime.now() - latest_backup["modified"]).days >= 15
        ):
            alerts.append({
                "title": "Database backup",
                "text": (
                    "No managed backup has been created yet."
                    if latest_backup is None
                    else "The most recent managed backup is at least 15 days old."
                ),
                "href": url_for("admin_backups"),
            })

    return render_template(
        "admin_notifications.html",
        alerts=alerts,
        order_edits=order_edits,
        show_order_edits=show_order_edits,
        show_audit=show_audit,
        show_finance=show_finance,
    )


_MANAGED_BACKUP_NAME = re.compile(
    r"^gtm-catalog-(?:backup|safety)-\d{8}-\d{6}-[a-f0-9]{8}\.sqlite3$"
)
_MANAGED_BACKUP_LIMIT = 15
_MANAGED_BACKUP_MAX_UPLOAD = 100 * 1024 * 1024


def _managed_backup_dir():
    return os.path.join(os.path.dirname(db.DATABASE_FILE), "backups")


def _managed_backup_files():
    backup_dir = _managed_backup_dir()
    if not os.path.isdir(backup_dir):
        return []
    files = []
    for name in os.listdir(backup_dir):
        path = os.path.join(backup_dir, name)
        if _MANAGED_BACKUP_NAME.fullmatch(name) and os.path.isfile(path):
            files.append(
                {
                    "name": name,
                    "size": os.path.getsize(path),
                    "modified": datetime.fromtimestamp(
                        os.path.getmtime(path)
                    ),
                    "safety": name.startswith("gtm-catalog-safety-"),
                }
            )
    return sorted(files, key=lambda item: item["modified"], reverse=True)


def _validate_managed_backup(path):
    with sqlite3.connect(path) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ValueError("The selected file is not a valid SQLite backup.")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not {"products", "orders", "order_items"}.issubset(tables):
            raise ValueError("The selected backup is missing required catalog tables.")


def _create_managed_backup(kind="backup"):
    backup_dir = _managed_backup_dir()
    os.makedirs(backup_dir, exist_ok=True)
    if not os.path.isfile(db.DATABASE_FILE):
        raise FileNotFoundError("The application database is not available.")

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    filename = f"gtm-catalog-{kind}-{timestamp}-{suffix}.sqlite3"
    destination = os.path.join(backup_dir, filename)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".backup-", suffix=".sqlite3", dir=backup_dir, delete=False
        ) as temporary:
            temporary_path = temporary.name
        with sqlite3.connect(db.DATABASE_FILE) as source, sqlite3.connect(
            temporary_path
        ) as target:
            source.backup(target)
        _validate_managed_backup(temporary_path)
        os.replace(temporary_path, destination)
    except Exception:
        if temporary_path and os.path.exists(temporary_path):
            os.remove(temporary_path)
        raise

    backups = _managed_backup_files()
    ordinary = [item for item in backups if not item["safety"]]
    for item in ordinary[_MANAGED_BACKUP_LIMIT:]:
        os.remove(os.path.join(backup_dir, item["name"]))
    safety_copies = [item for item in backups if item["safety"]]
    for item in safety_copies[5:]:
        os.remove(os.path.join(backup_dir, item["name"]))
    return filename


def _restore_managed_backup(path):
    _validate_managed_backup(path)
    safety_name = _create_managed_backup("safety")
    safety_path = os.path.join(_managed_backup_dir(), safety_name)
    try:
        with sqlite3.connect(path) as source, sqlite3.connect(
            db.DATABASE_FILE
        ) as target:
            source.backup(target)
        db.init_db()
    except Exception as restore_error:
        try:
            with sqlite3.connect(safety_path) as source, sqlite3.connect(
                db.DATABASE_FILE
            ) as target:
                source.backup(target)
            db.init_db()
        except Exception as rollback_error:
            raise RuntimeError(
                "Restore failed, and automatic rollback from the safety backup "
                f"also failed: {rollback_error}"
            ) from restore_error
        raise
    return safety_name


@app.route("/admin/backups")
def admin_backups():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    return render_template("admin_backups.html", backups=_managed_backup_files())


@app.route("/admin/backups/create", methods=["POST"])
def admin_backup_create():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    try:
        filename = _create_managed_backup()
    except (OSError, sqlite3.Error, ValueError) as error:
        flash(f"Backup could not be created: {error}", "danger")
    else:
        flash(f"Backup created: {filename}", "success")
    return redirect(url_for("admin_backups"))


@app.route("/admin/backups/<filename>/download")
def admin_backup_download(filename):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    if not _MANAGED_BACKUP_NAME.fullmatch(filename):
        abort(404)
    return send_from_directory(
        _managed_backup_dir(), filename, as_attachment=True, mimetype="application/vnd.sqlite3"
    )


@app.route("/admin/backups/restore", methods=["POST"])
def admin_backup_restore():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    filename = (request.form.get("filename") or "").strip()
    if (
        not _MANAGED_BACKUP_NAME.fullmatch(filename)
        or request.form.get("confirmation", "").strip() != f"RESTORE {filename}"
    ):
        flash("Select a valid backup and type its full name to confirm restore.", "danger")
        return redirect(url_for("admin_backups"))
    path = os.path.join(_managed_backup_dir(), filename)
    if not os.path.isfile(path):
        abort(404)
    try:
        safety_name = _restore_managed_backup(path)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
        flash(f"Restore failed: {error}", "danger")
    else:
        flash(f"Restore completed. Pre-restore safety copy: {safety_name}", "success")
    return redirect(url_for("admin_backups"))


@app.route("/admin/backups/restore-upload", methods=["POST"])
def admin_backup_restore_upload():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    if request.content_length and request.content_length > _MANAGED_BACKUP_MAX_UPLOAD:
        flash("Backup uploads are limited to 100 MB.", "danger")
        return redirect(url_for("admin_backups"))
    uploaded = request.files.get("backup_file")
    if not uploaded or not uploaded.filename:
        flash("Choose a SQLite backup file to restore.", "danger")
        return redirect(url_for("admin_backups"))

    os.makedirs(_managed_backup_dir(), exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".restore-upload-",
            suffix=".sqlite3",
            dir=_managed_backup_dir(),
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
        uploaded.save(temporary_path)
        if os.path.getsize(temporary_path) > _MANAGED_BACKUP_MAX_UPLOAD:
            raise ValueError("Backup uploads are limited to 100 MB.")
        if request.form.get("confirmation", "").strip() != "RESTORE":
            raise ValueError("Type RESTORE to confirm replacing the live database.")
        safety_name = _restore_managed_backup(temporary_path)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
        flash(f"Restore failed: {error}", "danger")
    else:
        flash(f"Restore completed. Pre-restore safety copy: {safety_name}", "success")
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.remove(temporary_path)
    return redirect(url_for("admin_backups"))


@app.route("/admin/backup")
def admin_backup():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if not _can_manage_owner_accounts(current_staff_user()):
        abort(403)
    if not os.path.isfile(db.DATABASE_FILE):
        flash("Database file is not available for backup.", "danger")
        return redirect(url_for("admin"))

    temporary = tempfile.NamedTemporaryFile(
        prefix="gtm-catalog-backup-", suffix=".sqlite3", delete=False
    )
    backup_path = temporary.name
    temporary.close()
    source = target = None
    try:
        source = sqlite3.connect(db.DATABASE_FILE)
        target = sqlite3.connect(backup_path)
        source.backup(target)
    except sqlite3.Error:
        if os.path.exists(backup_path):
            os.remove(backup_path)
        raise
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()

    response = send_file(
        backup_path,
        mimetype="application/vnd.sqlite3",
        as_attachment=True,
        download_name=f"gtm-catalog-backup-{datetime.now():%Y-%m-%d}.sqlite3",
    )

    def remove_temporary_backup():
        if os.path.exists(backup_path):
            os.remove(backup_path)

    response.call_on_close(remove_temporary_backup)
    return response


@app.route("/admin/inventory")
def admin_inventory():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    locations = _staff_stock_locations()
    if not locations:
        abort(403)
    user = current_staff_user()
    home_location_id = (
        db.get_staff_user_home_stock_location_id(user["id"])
        if user and user.get("id")
        else None
    )
    default_location_id = next(
        (
            location["id"]
            for location in locations
            if location["id"] == home_location_id
        ),
        next(
            (location["id"] for location in locations if location["is_default"]),
            locations[0]["id"],
        ),
    )
    try:
        selected_location_id = int(
            request.args.get("location_id", str(default_location_id))
        )
    except ValueError:
        flash("Choose a valid stock location.", "danger")
        return redirect(url_for("admin_inventory"))
    if not any(location["id"] == selected_location_id for location in locations):
        abort(403)
    products = db.get_inventory_products(selected_location_id)
    selected_location_kind = next(
        location["kind"]
        for location in locations
        if location["id"] == selected_location_id
    )
    raw_product_pk = request.args.get("product_id", "").strip()
    selected_product_pk = None
    if raw_product_pk:
        try:
            selected_product_pk = int(raw_product_pk)
        except ValueError:
            flash("Choose a valid product.", "danger")
            return redirect(url_for("admin_inventory", location_id=selected_location_id))
        if not any(product["id"] == selected_product_pk for product in products):
            flash("Product not found.", "danger")
            return redirect(url_for("admin_inventory", location_id=selected_location_id))

    return render_template(
        "admin_inventory.html",
        products=products,
        movements=db.get_stock_movements(
            selected_product_pk, location_id=selected_location_id
        ),
        stock_locations=locations,
        location_classification_labels=db.STOCK_LOCATION_CLASSIFICATION_LABELS,
        selected_location_id=selected_location_id,
        selected_location_kind=selected_location_kind,
        selected_product_pk=selected_product_pk,
        total_units=sum(
            (product["pool_quantity"] or 0) + (product["display_quantity"] or 0)
            for product in products
            if not product["pool_id"] or product["pool_id"] == product["id"]
        ),
        stocked_products=sum(
            product["quantity"] > 0 or product["display_quantity"] > 0
            for product in products
        ),
    )


@app.route("/admin/inventory/movement", methods=["POST"])
def admin_inventory_movement():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    try:
        product_pk = int(request.form.get("product_pk", ""))
        movement_type = request.form.get("movement_type", "").strip()
        location_id = _require_stock_location_access(
            request.form.get("location_id", "1")
        )
        db.record_stock_movement(
            product_pk,
            request.form.get("quantity", ""),
            movement_type,
            reference=request.form.get("reference", ""),
            note=request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            location_id=location_id,
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Enter a valid stock movement.", "danger")
        return redirect(url_for(
            "admin_inventory", location_id=request.form.get("location_id", "1")
        ))
    flash("Stock movement recorded.", "success")
    return redirect(url_for(
        "admin_inventory",
        product_id=product_pk,
        location_id=request.form.get("location_id", "1"),
    ))


@app.route("/admin/inventory/display-movement", methods=["POST"])
def admin_inventory_display_movement():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    location_id = request.form.get("location_id", "1")
    try:
        location_id = _require_stock_location_access(location_id)
        product_pk = int(request.form.get("product_pk", ""))
        db.transfer_stock_display(
            product_pk,
            request.form.get("quantity", ""),
            location_id,
            request.form.get("direction", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            reference=request.form.get("reference", ""),
            note=request.form.get("note", ""),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Enter a valid display-stock transfer.", "danger")
        return redirect(url_for("admin_inventory", location_id=location_id))
    flash("Display-stock transfer recorded.", "success")
    return redirect(url_for("admin_inventory", location_id=location_id))


@app.route("/admin/inventory/display-all", methods=["POST"])
def admin_inventory_display_all():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    location_id = request.form.get("location_id", "1")
    try:
        location_id = _require_stock_location_access(location_id)
        count = db.transfer_all_stock_to_display(
            location_id, actor=session.get("admin_username", ADMIN_USERNAME)
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Could not issue warehouse stock to display.", "danger")
        return redirect(url_for("admin_inventory", location_id=location_id))
    flash(f"Moved stock for {count} product(s) to display.", "success")
    return redirect(url_for("admin_inventory", location_id=location_id))


@app.route("/admin/inventory/transfer", methods=["POST"])
def admin_inventory_transfer():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        product_pk = int(request.form.get("product_pk", ""))
        from_location_id = int(request.form.get("from_location_id", ""))
        to_location_id = int(request.form.get("to_location_id", ""))
        _require_stock_location_access(from_location_id)
        _require_stock_location_access(to_location_id)
        db.transfer_stock(
            product_pk,
            request.form.get("quantity", ""),
            from_location_id,
            to_location_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
            reference=request.form.get("reference", ""),
            note=request.form.get("note", ""),
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Enter a valid stock transfer.", "danger")
        return redirect(url_for(
            "admin_inventory",
            location_id=request.form.get("from_location_id", "1"),
        ))
    flash("Stock transferred; both location ledgers were updated.", "success")
    return redirect(url_for(
        "admin_inventory",
        location_id=from_location_id,
        product_id=product_pk,
    ))


@app.route("/admin/inventory/transfers", methods=["GET", "POST"])
def admin_stock_transfers():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    locations = _staff_stock_locations()
    allowed_location_ids = {location["id"] for location in locations}
    if request.method == "POST":
        try:
            from_location_id = _require_stock_location_access(
                request.form.get("from_location_id", "")
            )
            to_location_id = _require_stock_location_access(
                request.form.get("to_location_id", "")
            )
            product_ids = request.form.getlist("product_pk")
            quantities = request.form.getlist("quantity")
            if len(product_ids) != len(quantities):
                raise ValueError("Each transfer product needs a quantity.")
            transfer_id = db.create_stock_transfer(
                from_location_id,
                to_location_id,
                [
                    {"product_pk": product_pk, "quantity": quantity}
                    for product_pk, quantity in zip(product_ids, quantities)
                    if product_pk or quantity
                ],
                actor=session.get("admin_username", ADMIN_USERNAME),
                note=request.form.get("note", ""),
            )
        except (TypeError, ValueError) as exc:
            flash(str(exc) or "Enter a valid stock transfer.", "danger")
            return redirect(url_for("admin_stock_transfers"))
        flash("Stock transfer created. Load the items when they are ready.", "success")
        return redirect(url_for("admin_stock_transfer_detail", transfer_id=transfer_id))

    raw_source_id = request.args.get("from_location_id", "")
    if raw_source_id:
        source_id = _require_stock_location_access(raw_source_id)
    else:
        source_id = next(
            (location["id"] for location in locations if location["is_default"]),
            locations[0]["id"] if locations else None,
        )
    return render_template(
        "admin_stock_transfers.html",
        stock_locations=locations,
        source_location_id=source_id,
        products=db.get_inventory_products(source_id) if source_id else [],
        transfers=db.get_stock_transfers(allowed_location_ids),
    )


@app.route("/admin/inventory/transfers/<int:transfer_id>")
def admin_stock_transfer_detail(transfer_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    transfer, items = db.get_stock_transfer(transfer_id)
    if transfer is None:
        abort(404)
    user_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    can_source = transfer["from_location_id"] in user_location_ids
    can_destination = transfer["to_location_id"] in user_location_ids
    if not (can_source or can_destination):
        abort(403)
    shortages = db.get_stock_transfer_shortages(transfer_id)
    return render_template(
        "admin_stock_transfer_detail.html",
        transfer=transfer,
        items=items,
        shortages=shortages,
        can_source=can_source,
        can_destination=can_destination,
    )


@app.route(
    "/admin/inventory/transfers/<int:transfer_id>/action",
    methods=["POST"],
)
def admin_stock_transfer_action(transfer_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    transfer, items = db.get_stock_transfer(transfer_id)
    if transfer is None:
        abort(404)
    user_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    can_source = transfer["from_location_id"] in user_location_ids
    can_destination = transfer["to_location_id"] in user_location_ids
    action = request.form.get("action", "")
    needs_source = action in {"loading", "send", "cancel"}
    needs_destination = action in {"arrive", "shortage"}
    if (
        (needs_source and not can_source)
        or (needs_destination and not can_destination)
        or (action == "return" and not (can_source or can_destination))
        or not (needs_source or needs_destination or action == "return")
    ):
        abort(403)
    received_quantities = {
        item["id"]: request.form.get(f"received_{item['id']}", "")
        for item in items
    }
    shortage_quantities = {
        item["id"]: request.form.get(f"shortage_{item['id']}", "")
        for item in items
    }
    try:
        db.act_on_stock_transfer(
            transfer_id,
            action,
            received_quantities=received_quantities,
            shortage_quantities=shortage_quantities,
            shortage_kind=request.form.get("kind", "loss"),
            reason=request.form.get("reason", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc) or "Could not update the stock transfer.", "danger")
    else:
        flash("Stock transfer updated.", "success")
    return redirect(
        url_for("admin_stock_transfer_detail", transfer_id=transfer_id)
    )


@app.route("/admin/inventory/losses", methods=["GET", "POST"])
def admin_stock_losses():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    locations = _staff_stock_locations()
    if not locations:
        abort(403)

    if request.method == "POST":
        try:
            location_id = _require_stock_location_access(
                request.form.get("location_id", "")
            )
            product_pk = int(request.form.get("product_pk", ""))
            loss_id = db.record_stock_loss(
                product_pk,
                request.form.get("quantity", ""),
                location_id,
                request.form.get("kind", ""),
                request.form.get("reason", ""),
                note=request.form.get("note", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
                place_id=request.form.get("place_id", ""),
                zone=request.form.get("zone", "warehouse"),
            )
        except (TypeError, ValueError) as exc:
            flash(str(exc) or "Enter a valid stock loss.", "danger")
            return redirect(url_for("admin_stock_losses"))
        flash(f"Stock loss #{loss_id} recorded.", "success")
        return redirect(
            url_for("admin_stock_losses", location_id=location_id)
        )

    default_location_id = next(
        (location["id"] for location in locations if location["is_default"]),
        locations[0]["id"],
    )
    try:
        selected_location_id = int(
            request.args.get("location_id", str(default_location_id))
        )
    except ValueError:
        flash("Choose a valid stock location.", "danger")
        return redirect(url_for("admin_stock_losses"))
    if selected_location_id not in {location["id"] for location in locations}:
        abort(403)
    selected_location_kind = next(
        location["kind"]
        for location in locations
        if location["id"] == selected_location_id
    )
    return render_template(
        "admin_stock_losses.html",
        stock_locations=locations,
        selected_location_id=selected_location_id,
        selected_location_kind=selected_location_kind,
        products=db.get_inventory_products(selected_location_id),
        losses=db.get_stock_losses(selected_location_id),
        places=db.get_stock_places(selected_location_id),
    )


@app.route("/admin/inventory/places", methods=["GET", "POST"])
def admin_stock_places():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    locations = _staff_stock_locations()
    if not locations:
        abort(403)

    if request.method == "POST":
        try:
            location_id = _require_stock_location_access(
                request.form.get("location_id", "")
            )
            action = request.form.get("action", "create")
            actor = session.get("admin_username", ADMIN_USERNAME)
            if action == "create":
                db.create_stock_place(
                    location_id,
                    request.form.get("name", ""),
                    kind=request.form.get("kind", "zone"),
                    parent_id=request.form.get("parent_id", ""),
                    note=request.form.get("note", ""),
                    actor=actor,
                )
                flash("Storage place created.", "success")
            elif action == "move":
                db.move_stock_between_places(
                    request.form.get("product_pk", ""),
                    request.form.get("quantity", ""),
                    location_id,
                    request.form.get("from_place_id", ""),
                    request.form.get("to_place_id", ""),
                    actor=actor,
                )
                flash("Stock moved between storage places.", "success")
            elif action == "delete":
                db.delete_stock_place(
                    location_id,
                    request.form.get("place_id", ""),
                )
                flash("Storage place deactivated.", "success")
            else:
                raise ValueError("Choose a valid storage-place action.")
        except (TypeError, ValueError) as exc:
            flash(str(exc) or "Could not update the storage place.", "danger")
            return redirect(url_for("admin_stock_places"))
        return redirect(
            url_for("admin_stock_places", location_id=location_id)
        )

    default_location_id = next(
        (location["id"] for location in locations if location["is_default"]),
        locations[0]["id"],
    )
    try:
        selected_location_id = int(
            request.args.get("location_id", str(default_location_id))
        )
    except ValueError:
        flash("Choose a valid stock location.", "danger")
        return redirect(url_for("admin_stock_places"))
    if selected_location_id not in {location["id"] for location in locations}:
        abort(403)
    places = db.get_stock_places(selected_location_id)
    return render_template(
        "admin_stock_places.html",
        stock_locations=locations,
        selected_location_id=selected_location_id,
        products=db.get_inventory_products(selected_location_id),
        places=places,
        place_balances=db.get_stock_place_balances(selected_location_id),
    )


@app.route("/admin/inventory/locations", methods=["POST"])
def admin_stock_location_create():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        raw_parent_location_id = request.form.get(
            "parent_location_id", ""
        ).strip()
        parent_location_id = (
            _require_stock_location_access(raw_parent_location_id)
            if raw_parent_location_id
            else None
        )
        location_id = db.create_stock_location(
            request.form.get("name", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            parent_location_id=parent_location_id,
            kind=(
                "warehouse_shop"
                if request.form.get("classification") == "warehouse_shop"
                else "warehouse"
            ),
            classification=request.form.get("classification", "sub_warehouse"),
            city=request.form.get("city", ""),
            note=request.form.get("note", ""),
            land_width=request.form.get("land_width"),
            land_length=request.form.get("land_length"),
            building_width=request.form.get("building_width"),
            building_length=request.form.get("building_length"),
            floors=request.form.get("floors", ""),
        )
        user = current_staff_user()
        if (
            parent_location_id is None
            and user
            and user.get("id")
            and user["role_name"] not in {"owner", "finance"}
        ):
            assigned_ids = db.get_staff_user_stock_location_ids(user["id"])
            db.set_staff_user_stock_locations(
                user["id"], [*assigned_ids, location_id]
            )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_inventory"))
    flash("Stock location created.", "success")
    return redirect(url_for("admin_inventory", location_id=location_id))


@app.route("/admin/inventory/locations/<int:location_id>/edit", methods=["POST"])
def admin_stock_location_edit(location_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        _require_stock_location_access(location_id)
        raw_parent_location_id = request.form.get("parent_location_id", "").strip()
        parent_location_id = (
            _require_stock_location_access(raw_parent_location_id)
            if raw_parent_location_id
            else None
        )
        current = next(
            (
                location
                for location in db.get_stock_locations()
                if location["id"] == location_id
            ),
            None,
        )
        if current is None:
            abort(404)
        if (
            not raw_parent_location_id
            and current["parent_location_id"]
            and current["parent_location_id"]
            not in {location["id"] for location in _staff_stock_locations()}
        ):
            parent_location_id = current["parent_location_id"]
        db.update_stock_location(
            location_id,
            request.form.get("name", ""),
            parent_location_id=parent_location_id,
            kind=(
                "warehouse_shop"
                if request.form.get("classification", current["classification"])
                == "warehouse_shop"
                else "warehouse"
            ),
            classification=request.form.get(
                "classification", current["classification"]
            ),
            city=request.form.get("city", ""),
            note=request.form.get("note", ""),
            land_width=request.form.get("land_width"),
            land_length=request.form.get("land_length"),
            building_width=request.form.get("building_width"),
            building_length=request.form.get("building_length"),
            floors=request.form.get("floors", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Stock location updated.", "success")
    return redirect(url_for("admin_inventory", location_id=location_id))


@app.route(
    "/admin/inventory/locations/<int:location_id>/delete", methods=["POST"]
)
def admin_stock_location_delete(location_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        _require_stock_location_access(location_id)
        db.delete_stock_location(location_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Stock location archived.", "success")
    return redirect(url_for("admin_inventory"))


@app.route("/admin/stock-counts")
def admin_stock_counts():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    locations = _staff_stock_locations()
    allowed_location_ids = {location["id"] for location in locations}
    return render_template(
        "admin_stock_counts.html",
        counts=[
            count
            for count in db.get_stock_counts()
            if count["location_id"] in allowed_location_ids
        ],
        stock_locations=locations,
    )


@app.route("/admin/stock-counts/create", methods=["POST"])
def admin_stock_count_create():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    location_id = _require_stock_location_access(
        request.form.get("location_id", "1")
    )
    try:
        count_id = db.create_stock_count(
            actor=session.get("admin_username", ADMIN_USERNAME),
            location_id=location_id,
        )
    except Exception as exc:
        app.logger.exception("Failed to create stock count")
        flash(f"Could not create stock count: {exc}", "danger")
        return redirect(url_for("admin_stock_counts"))
    flash("Stock count created. Enter the physical quantity for every product.", "success")
    return redirect(url_for("admin_stock_count_detail", count_id=count_id))


@app.route("/admin/stock-counts/<int:count_id>")
def admin_stock_count_detail(count_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    count, lines = db.get_stock_count(count_id)
    if count is None:
        flash("Stock count not found.", "danger")
        return redirect(url_for("admin_stock_counts"))
    _require_stock_location_access(count["location_id"])
    return render_template(
        "admin_stock_count_detail.html",
        count=count,
        lines=lines,
    )


@app.route("/admin/stock-counts/<int:count_id>/save", methods=["POST"])
def admin_stock_count_save(count_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    count, lines = db.get_stock_count(count_id)
    if count is None:
        flash("Stock count not found.", "danger")
        return redirect(url_for("admin_stock_counts"))
    _require_stock_location_access(count["location_id"])
    try:
        counts = {
            line["id"]: request.form.get(f"count_{line['id']}", "")
            for line in lines
        }
        db.save_stock_count(count_id, counts)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Physical quantities saved.", "success")
    return redirect(url_for("admin_stock_count_detail", count_id=count_id))


@app.route("/admin/stock-counts/<int:count_id>/approve", methods=["POST"])
def admin_stock_count_approve(count_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    count, _lines = db.get_stock_count(count_id)
    if count is None:
        flash("Stock count not found.", "danger")
        return redirect(url_for("admin_stock_counts"))
    _require_stock_location_access(count["location_id"])
    try:
        db.approve_stock_count(
            count_id, actor=session.get("admin_username", ADMIN_USERNAME)
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Count approved; stock balances and the ledger were updated.", "success")
    return redirect(url_for("admin_stock_count_detail", count_id=count_id))


@app.route("/admin/stock-counts/<int:count_id>/delete", methods=["POST"])
def admin_stock_count_delete(count_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    count, _lines = db.get_stock_count(count_id)
    if count is None:
        flash("Stock count not found.", "danger")
        return redirect(url_for("admin_stock_counts"))
    _require_stock_location_access(count["location_id"])
    try:
        db.delete_stock_count(count_id)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_stock_count_detail", count_id=count_id))
    flash("Draft stock count deleted.", "success")
    return redirect(url_for("admin_stock_counts"))


PURCHASE_FX_CURRENCIES = ("USD", "THB", "RMB", "INR")


def _purchase_order_form_context(form_data=None):
    products = db.get_inventory_products()
    stock_locations = _staff_stock_locations()
    if not stock_locations:
        abort(403)
    suppliers = sorted({
        product["supplier"].strip()
        for product in products
        if product["supplier"] and product["supplier"].strip()
    }, key=str.casefold)
    return {
        "products": products,
        "stock_locations": stock_locations,
        "suppliers": suppliers,
        "fx_currencies": PURCHASE_FX_CURRENCIES,
        "form_data": form_data or {
            "supplier": "",
            "invoice_number": "",
            "order_date": datetime.now().strftime("%Y-%m-%d"),
            "note": "",
            "extra_cost": "",
            "extra_note": "",
            "fx_currency": "",
            "fx_amount": "",
            "fx_rate": "",
            "location_id": str(stock_locations[0]["id"]),
            "lines": [{}],
        },
    }


def purchase_order_costing(items, extra_cost):
    goods_total = sum(
        float(item["ordered_quantity"] or 0) * float(item["unit_cost"] or 0)
        for item in items
    )
    lines = []
    for item in items:
        goods = float(item["ordered_quantity"] or 0) * float(item["unit_cost"] or 0)
        allocated_extra = (
            float(extra_cost or 0) * goods / goods_total
            if goods_total > 0
            else 0
        )
        risk = goods * float(item["risk_pct"] or 0) / 100
        decision_cost = goods + allocated_extra + risk
        lines.append({
            "item": item,
            "goods": goods,
            "extra": allocated_extra,
            "risk": risk,
            "decision": decision_cost,
            "unit": decision_cost / item["ordered_quantity"],
        })
    return {
        "lines": lines,
        "goods": goods_total,
        "extra": float(extra_cost or 0),
        "risk": sum(line["risk"] for line in lines),
        "decision": sum(line["decision"] for line in lines),
    }


def purchase_fx_memo(purchase_order):
    currency = purchase_order.get("fx_currency")
    rate = purchase_order.get("fx_rate")
    amount = purchase_order.get("fx_amount")
    if not currency or not rate:
        return None
    rate_text = f"{rate:,.4f}".rstrip("0").rstrip(".")
    if amount is not None:
        return f"{currency} {amount:,.2f} × {rate_text} Ks ≈ {amount * rate:,.2f} Ks"
    return f"{currency} · {rate_text} Ks"


@app.route("/admin/purchases")
def admin_purchases():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    allowed_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    return render_template(
        "admin_purchases.html",
        purchase_orders=[
            purchase_order
            for purchase_order in db.get_purchase_orders()
            if purchase_order["location_id"] in allowed_location_ids
        ],
    )


@app.route("/admin/purchases/new", methods=["GET", "POST"])
def admin_purchase_order_new():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    if request.method == "POST":
        location_id = _require_stock_location_access(
            request.form.get("location_id", "1")
        )
        product_pks = request.form.getlist("product_pk")
        quantities = request.form.getlist("quantity")
        unit_costs = request.form.getlist("unit_cost")
        line_count = max(len(product_pks), len(quantities), len(unit_costs))
        lines = []
        form_lines = []
        try:
            for index in range(line_count):
                product_pk = product_pks[index] if index < len(product_pks) else ""
                quantity = quantities[index] if index < len(quantities) else ""
                unit_cost = unit_costs[index] if index < len(unit_costs) else ""
                form_lines.append({
                    "product_pk": product_pk,
                    "quantity": quantity,
                    "unit_cost": unit_cost,
                })
                if not any((product_pk.strip(), quantity.strip(), unit_cost.strip())):
                    continue
                if not product_pk.strip():
                    raise ValueError("Choose a product for every non-empty purchase line.")
                lines.append({
                    "product_pk": product_pk,
                    "quantity": quantity,
                    "unit_cost": unit_cost or 0,
                })
            purchase_order_id = db.create_purchase_order(
                request.form.get("supplier", ""),
                lines,
                order_date=request.form.get("order_date"),
                invoice_number=request.form.get("invoice_number", ""),
                note=request.form.get("note", ""),
                actor=session.get("admin_username", ADMIN_USERNAME),
                extra_cost=request.form.get("extra_cost", "0"),
                extra_note=request.form.get("extra_note", ""),
                fx_currency=request.form.get("fx_currency", ""),
                fx_amount=request.form.get("fx_amount") or None,
                fx_rate=request.form.get("fx_rate") or None,
                location_id=location_id,
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return render_template(
                "admin_purchase_order_form.html",
                **_purchase_order_form_context({
                    "supplier": request.form.get("supplier", ""),
                    "invoice_number": request.form.get("invoice_number", ""),
                    "order_date": request.form.get("order_date", ""),
                    "note": request.form.get("note", ""),
                    "extra_cost": request.form.get("extra_cost", ""),
                    "extra_note": request.form.get("extra_note", ""),
                    "fx_currency": request.form.get("fx_currency", ""),
                    "fx_amount": request.form.get("fx_amount", ""),
                    "fx_rate": request.form.get("fx_rate", ""),
                    "location_id": request.form.get("location_id", "1"),
                    "lines": form_lines or [{}],
                }),
            )
        flash("Purchase order created. Receive quantities only after goods arrive.", "success")
        return redirect(
            url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
        )
    return render_template(
        "admin_purchase_order_form.html", **_purchase_order_form_context()
    )


@app.route("/admin/purchases/<int:purchase_order_id>")
def admin_purchase_order_detail(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    return render_template(
        "admin_purchase_order_detail.html",
        purchase_order=purchase_order,
        payment_date=datetime.now().date().isoformat(),
        purchase_request=(
            db.get_purchase_request(purchase_order["request_id"])
            if purchase_order.get("request_id") is not None
            else None
        ),
        items=items,
        costing=purchase_order_costing(items, purchase_order["extra_cost"]),
        fx_memo=purchase_fx_memo(purchase_order),
        settlement_id=db.get_supplier_settlement_for_purchase(purchase_order_id),
        prepayments=db.get_purchase_order_prepayments(purchase_order_id),
        prepayment_form_token=uuid.uuid4().hex,
    )


@app.route(
    "/admin/purchases/<int:purchase_order_id>/prepayment", methods=["POST"]
)
def admin_purchase_order_prepayment(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, _items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    try:
        db.record_purchase_order_prepayment(
            purchase_order_id,
            request.form.get("paid_at", ""),
            request.form.get("amount", ""),
            request.form.get("pay_method", ""),
            request.form.get("pay_ref", ""),
            foreign_amount=request.form.get("foreign_amount", ""),
            currency=request.form.get("currency", ""),
            fx_rate=request.form.get("fx_rate", ""),
            note=request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Supplier prepayment recorded.", "success")
    return redirect(
        url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
    )


@app.route(
    "/admin/purchases/<int:purchase_order_id>/costing", methods=["POST"]
)
def admin_purchase_order_costing(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, _items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    try:
        db.update_purchase_order_costing(
            purchase_order_id,
            extra_cost=request.form.get("extra_cost", "0"),
            extra_note=request.form.get("extra_note", ""),
            fx_currency=request.form.get("fx_currency", ""),
            fx_amount=request.form.get("fx_amount") or None,
            fx_rate=request.form.get("fx_rate") or None,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Purchase costing notes updated.", "success")
    return redirect(
        url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
    )


@app.route(
    "/admin/purchases/<int:purchase_order_id>/receive", methods=["POST"]
)
def admin_purchase_order_receive(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    quantities = {
        item["id"]: request.form.get(f"received_{item['id']}", "")
        for item in items
    }
    expiry_dates = {
        item["id"]: request.form.get(f"expiry_{item['id']}", "")
        for item in items
    }
    try:
        db.receive_purchase_order(
            purchase_order_id,
            quantities,
            actor=session.get("admin_username", ADMIN_USERNAME),
            expiry_dates=expiry_dates,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Received quantities added to inventory and recorded in the ledger.", "success")
    return redirect(
        url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
    )


@app.route("/admin/expiry")
def admin_expiry():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    allowed_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    return render_template(
        "admin_expiry.html",
        batches=[
            batch
            for batch in db.get_expiring_purchase_batches()
            if batch["location_id"] in allowed_location_ids
        ],
        cutoff=(datetime.now().date() + timedelta(days=60)).isoformat(),
        today=datetime.now().date().isoformat(),
    )


@app.route(
    "/admin/purchases/<int:purchase_order_id>/check", methods=["POST"]
)
def admin_purchase_order_check(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    base_prices = {
        item["id"]: request.form.get(f"base_price_{item['id']}", "")
        for item in items
    }
    try:
        db.review_purchase_order(
            purchase_order_id,
            base_prices,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Purchase checked. Confirmed Base Prices were updated.", "success")
    return redirect(
        url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
    )


@app.route(
    "/admin/purchases/<int:purchase_order_id>/cancel", methods=["POST"]
)
def admin_purchase_order_cancel(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, _items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    try:
        db.cancel_purchase_order(purchase_order_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Purchase order cancelled.", "success")
    return redirect(
        url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
    )


@app.route("/admin/buy-list")
def admin_buy_list():
    day = (request.args.get("day") or "").strip()
    if day:
        try:
            rows = db.get_demand_buy_list(day)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_buy_list"))
    else:
        rows = db.get_demand_buy_list()
    groups = {}
    for row in rows:
        groups.setdefault(row["supplier"], []).append(row)
    return render_template(
        "admin_buy_list.html",
        groups=groups,
        day=day,
        today=datetime.now().date().isoformat(),
    )


@app.route("/admin/purchase-requests/from-demand", methods=["POST"])
def admin_purchase_request_from_demand():
    day = (request.form.get("day") or "").strip() or None
    product_pks = request.form.getlist("product_pk")
    items = [
        {
            "product_pk": product_pk,
            "quantity": request.form.get(f"quantity_{product_pk}", ""),
        }
        for product_pk in product_pks
    ]
    try:
        request_id = db.create_purchase_request(
            request.form.get("supplier", ""),
            "demand",
            request.form.get("note", ""),
            items,
            actor=session.get("admin_username", ADMIN_USERNAME),
            demand_day=day,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_buy_list", day=day) if day else url_for("admin_buy_list"))
    flash("Demand purchase request created.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route("/admin/purchase-requests")
def admin_purchase_requests():
    kind = request.args.get("kind", "all")
    if kind not in {"all", "demand", "direct"}:
        kind = "all"
    return render_template(
        "admin_purchase_requests.html",
        requests=db.get_purchase_requests(kind=kind if kind != "all" else None),
        kind=kind,
    )


@app.route("/admin/purchase-requests/new", methods=["GET", "POST"])
def admin_purchase_request_new():
    if request.method == "POST":
        product_pks = request.form.getlist("product_pk")
        quantities = request.form.getlist("quantity")
        items = []
        if len(product_pks) != len(quantities):
            flash("Add a product and quantity for each request line.", "danger")
            return redirect(url_for("admin_purchase_request_new"))
        for product_pk, quantity in zip(product_pks, quantities):
            if not product_pk.strip() and not quantity.strip():
                continue
            items.append({"product_pk": product_pk, "quantity": quantity})
        try:
            request_id = db.create_purchase_request(
                request.form.get("supplier", ""),
                request.form.get("kind", ""),
                request.form.get("note", ""),
                items,
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_purchase_request_new"))
        flash("Supplier purchase request created.", "success")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    return render_template(
        "admin_purchase_request_form.html",
        products=db.get_inventory_products(),
        kind=request.args.get("kind", "direct"),
    )


@app.route("/admin/purchase-requests/<int:request_id>")
def admin_purchase_request_detail(request_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    allowed_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    all_purchase_orders = [
        order
        for order in db.get_purchase_orders()
        if order["location_id"] in allowed_location_ids
    ]
    purchase_orders = [
        order
        for order in all_purchase_orders
        if order["supplier"].strip().casefold()
        == purchase_request["supplier"].strip().casefold()
        and order["status"] != "cancelled"
        and order.get("request_id") in (None, request_id)
    ]
    purchase_order_by_id = {order["id"]: order for order in all_purchase_orders}
    return render_template(
        "admin_purchase_request_detail.html",
        purchase_request=purchase_request,
        purchase_orders=purchase_orders,
        purchase_order_by_id=purchase_order_by_id,
        other_requests=db.get_purchase_requests(kind=purchase_request["kind"]),
        products=db.get_inventory_products(),
        shipment_form_token=uuid.uuid4().hex,
        today_date=date.today().isoformat(),
        cancellation_form_tokens={
            line["id"]: uuid.uuid4().hex
            for line in purchase_request["items"]
        },
        direct_adjustment_form_token=uuid.uuid4().hex,
        direct_return_form_token=uuid.uuid4().hex,
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/update", methods=["POST"]
)
def admin_purchase_request_update(request_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    quantities = {
        line["id"]: request.form.get(f"quantity_{line['id']}", "")
        for line in purchase_request["items"]
    }
    try:
        db.update_purchase_request(
            request_id,
            request.form.get("supplier", ""),
            request.form.get("note", ""),
            quantities,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Purchase request updated.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/add-line", methods=["POST"]
)
def admin_purchase_request_add_line(request_id):
    try:
        db.add_purchase_request_line(
            request_id,
            request.form.get("product_pk", ""),
            request.form.get("quantity", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Product added to purchase request.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/remove-line/<int:line_id>",
    methods=["POST"],
)
def admin_purchase_request_remove_line(request_id, line_id):
    try:
        db.remove_purchase_request_line(request_id, line_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Request line removed.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/shipment", methods=["POST"]
)
def admin_purchase_request_shipment(request_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    for order in db.get_purchase_orders():
        if (
            order.get("request_id") == request_id
            and order["status"] != "cancelled"
        ):
            _require_stock_location_access(order["location_id"])

    line_ids = request.form.getlist("line_id")
    quantities = request.form.getlist("quantity")
    if len(line_ids) != len(quantities):
        flash("Add a shipped quantity for each selected request line.", "danger")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    items = [
        {"line_id": line_id, "quantity": quantity}
        for line_id, quantity in zip(line_ids, quantities)
        if str(quantity).strip()
    ]
    try:
        db.add_purchase_request_shipment(
            request_id,
            request.form.get("shipment_date", ""),
            request.form.get("transport_method", ""),
            request.form.get("transport_detail", ""),
            request.form.get("note", ""),
            items,
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Shipment recorded.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/direct-adjustment",
    methods=["POST"],
)
def admin_purchase_request_direct_adjustment(request_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    try:
        purchase_order_id = int(request.form.get("purchase_order_id", ""))
    except (TypeError, ValueError):
        purchase_order_id = 0
    order = next(
        (
            item for item in purchase_request.get("direct_purchase_orders", [])
            if item["id"] == purchase_order_id
        ),
        None,
    )
    if order is not None:
        _require_stock_location_access(order["location_id"])
    try:
        db.add_purchase_request_adjustment(
            request_id,
            purchase_order_id,
            request.form.get("adjustment_date", ""),
            request.form.get("amount", ""),
            request.form.get("reason", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Direct purchase adjustment recorded.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/direct-return",
    methods=["POST"],
)
def admin_purchase_request_direct_return(request_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    try:
        item_id = int(request.form.get("purchase_order_item_id", ""))
    except (TypeError, ValueError):
        item_id = 0
    item = next(
        (
            line for line in purchase_request.get("direct_return_lines", [])
            if line["purchase_order_item_id"] == item_id
        ),
        None,
    )
    if item is not None:
        _require_stock_location_access(item["location_id"])
    try:
        db.add_purchase_request_return(
            request_id,
            item_id,
            request.form.get("return_date", ""),
            request.form.get("quantity", ""),
            request.form.get("reason", ""),
            cost=request.form.get("cost", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Direct supplier return recorded and stock reduced.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/line/<int:line_id>/cancel",
    methods=["POST"],
)
def admin_purchase_request_line_cancel(request_id, line_id):
    purchase_request = db.get_purchase_request(request_id)
    if purchase_request is None:
        flash("Purchase request not found.", "danger")
        return redirect(url_for("admin_purchase_requests"))
    for order in db.get_purchase_orders():
        if (
            order.get("request_id") == request_id
            and order["status"] != "cancelled"
        ):
            _require_stock_location_access(order["location_id"])
    try:
        db.cancel_purchase_request_line(
            request_id,
            line_id,
            request.form.get("quantity", ""),
            request.form.get("reason", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Unreceived request quantity cancelled.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/merge", methods=["POST"]
)
def admin_purchase_request_merge(request_id):
    raw_target_id = request.form.get("target_id", "")
    try:
        target_id = int(raw_target_id)
        db.merge_purchase_requests(request_id, target_id)
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Choose a valid request to merge into.", "danger")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    flash("Purchase requests merged.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=target_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/cancel", methods=["POST"]
)
def admin_purchase_request_cancel(request_id):
    try:
        db.cancel_purchase_request(
            request_id,
            request.form.get("reason", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Purchase request cancelled.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/close", methods=["POST"]
)
def admin_purchase_request_close(request_id):
    try:
        db.close_purchase_request(
            request_id, actor=session.get("admin_username", ADMIN_USERNAME)
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Request closed; existing purchase orders remain receivable.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/create-purchase-order",
    methods=["POST"],
)
def admin_purchase_request_create_order(request_id):
    locations = _staff_stock_locations()
    if not locations:
        abort(403)
    try:
        purchase_order_id = db.create_purchase_order_from_request(
            request_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
            location_id=locations[0]["id"],
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    flash("Purchase order created and linked to this request.", "success")
    return redirect(
        url_for(
            "admin_purchase_order_detail",
            purchase_order_id=purchase_order_id,
        )
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/link-purchase-order",
    methods=["POST"],
)
def admin_purchase_request_link_order(request_id):
    raw_order_id = request.form.get("purchase_order_id", "")
    try:
        purchase_order_id = int(raw_order_id)
        purchase_order, _items = db.get_purchase_order(purchase_order_id)
        if purchase_order is None:
            raise ValueError("Choose a valid purchase order.")
        _require_stock_location_access(purchase_order["location_id"])
        db.link_purchase_order_to_request(request_id, purchase_order_id)
    except (TypeError, ValueError) as exc:
        flash(str(exc) or "Choose a valid purchase order.", "danger")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    flash("Existing purchase order linked to this request.", "success")
    return redirect(
        url_for("admin_purchase_request_detail", request_id=request_id)
    )


@app.route(
    "/admin/purchase-requests/<int:request_id>/receive/<int:purchase_order_id>"
)
def admin_purchase_request_receive(request_id, purchase_order_id):
    purchase_request = db.get_purchase_request(request_id)
    purchase_order, _items = db.get_purchase_order(purchase_order_id)
    if (
        purchase_request is None
        or purchase_order is None
        or purchase_order["request_id"] != request_id
    ):
        flash("This purchase order is not linked to the request.", "danger")
        return redirect(
            url_for("admin_purchase_request_detail", request_id=request_id)
        )
    _require_stock_location_access(purchase_order["location_id"])
    if purchase_order["status"] not in {"open", "partial"}:
        flash("This purchase order has no remaining quantities to receive.", "info")
        return redirect(
            url_for(
                "admin_purchase_order_detail",
                purchase_order_id=purchase_order_id,
            )
        )
    return redirect(
        url_for(
            "admin_purchase_order_detail",
            purchase_order_id=purchase_order_id,
        )
    )


@app.route("/admin/buy-flow")
def admin_buy_flow():
    requests = db.get_purchase_requests()
    allowed_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    purchase_orders = [
        order
        for order in db.get_purchase_orders()
        if order["location_id"] in allowed_location_ids
    ]
    linked_orders = [
        order for order in purchase_orders if order.get("request_id") is not None
    ]
    standalone_orders = [
        order
        for order in purchase_orders
        if order.get("request_id") is None and order["status"] != "cancelled"
    ]
    return render_template(
        "admin_buy_flow.html",
        requests=requests,
        linked_orders=linked_orders,
        standalone_orders=standalone_orders,
        request_by_id={item["id"]: item for item in requests},
    )


@app.route("/admin/settlements")
def admin_settlements():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    allowed_location_ids = {
        location["id"] for location in _staff_stock_locations()
    }
    return render_template(
        "admin_settlements.html",
        settlements=[
            settlement
            for settlement in db.get_supplier_settlements()
            if settlement["location_id"] in allowed_location_ids
        ],
        candidates=[
            purchase_order
            for purchase_order in db.get_supplier_settlement_candidates()
            if purchase_order["location_id"] in allowed_location_ids
        ],
    )


@app.route("/admin/purchases/<int:purchase_order_id>/settlement", methods=["POST"])
def admin_supplier_settlement_create(purchase_order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    purchase_order, _items = db.get_purchase_order(purchase_order_id)
    if purchase_order is None:
        flash("Purchase order not found.", "danger")
        return redirect(url_for("admin_purchases"))
    _require_stock_location_access(purchase_order["location_id"])
    try:
        settlement_id = db.create_supplier_settlement(
            purchase_order_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(
            url_for("admin_purchase_order_detail", purchase_order_id=purchase_order_id)
        )
    return redirect(url_for("admin_supplier_settlement_detail", settlement_id=settlement_id))


@app.route("/admin/settlements/<int:settlement_id>")
def admin_supplier_settlement_detail(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    settlement = db.get_supplier_settlement(settlement_id)
    if settlement is None:
        flash("Supplier settlement not found.", "danger")
        return redirect(url_for("admin_settlements"))
    _require_stock_location_access(settlement["location_id"])
    return render_template(
        "admin_settlement_detail.html",
        settlement=settlement,
        payment_date=datetime.now().date().isoformat(),
        payment_form_token=uuid.uuid4().hex,
        adjustment_form_token=uuid.uuid4().hex,
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/returns", methods=["POST"]
)
def admin_supplier_settlement_return_add(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        db.add_supplier_return(
            settlement_id,
            request.form.get("product_pk", ""),
            request.form.get("quantity", ""),
            request.form.get("reason", ""),
            cost=request.form.get("cost"),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Supplier return recorded and stock reduced.", "success")
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/returns/<int:return_id>/delete",
    methods=["POST"],
)
def admin_supplier_settlement_return_delete(settlement_id, return_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        db.delete_supplier_return(
            settlement_id,
            return_id,
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Supplier return removed and stock restored.", "success")
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/adjust", methods=["POST"]
)
def admin_supplier_settlement_adjust(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        db.update_supplier_settlement_adjustment(
            settlement_id,
            request.form.get("adjustment", "0"),
            request.form.get("adjustment_note", ""),
            adjustment_date=request.form.get("adjustment_date", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
            submission_token=request.form.get("submission_token", ""),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Settlement adjustment recorded.", "success")
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/send", methods=["POST"]
)
def admin_supplier_settlement_send(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        db.send_supplier_settlement(settlement_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Settlement figures locked and marked as sent to supplier.", "success")
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/confirm", methods=["POST"]
)
def admin_supplier_settlement_confirm(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        db.confirm_supplier_settlement(settlement_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Supplier confirmation recorded.", "success")
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route(
    "/admin/settlements/<int:settlement_id>/pay", methods=["POST"]
)
def admin_supplier_settlement_pay(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    _require_supplier_settlement_location_access(settlement_id)
    try:
        result = db.pay_supplier_settlement(
            settlement_id,
            request.form.get("paid_at", ""),
            request.form.get("pay_method", ""),
            request.form.get("pay_ref", ""),
            amount=request.form.get("amount") or None,
            foreign_amount=request.form.get("foreign_amount"),
            currency=request.form.get("currency", ""),
            fx_rate=request.form.get("fx_rate"),
            note=request.form.get("note", ""),
            submission_token=request.form.get("submission_token", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        if result["paid"]:
            flash("Supplier settlement is fully paid.", "success")
        else:
            flash(
                f"Partial payment recorded; {result['balance_due']:,.2f} Ks remains.",
                "success",
            )
    return redirect(
        url_for("admin_supplier_settlement_detail", settlement_id=settlement_id)
    )


@app.route("/admin/settlements/<int:settlement_id>/print")
def admin_supplier_settlement_print(settlement_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    settlement = db.get_supplier_settlement(settlement_id)
    if settlement is None:
        flash("Supplier settlement not found.", "danger")
        return redirect(url_for("admin_settlements"))
    _require_stock_location_access(settlement["location_id"])
    return render_template(
        "admin_settlement_print.html",
        settlement=settlement,
        business_profile=db.get_business_profile(),
    )


@app.route("/admin/orders/<int:order_id>")
def admin_order_detail(order_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    can_view_finance_flags = has_staff_permission("finance.manage")
    order, items = db.get_order(
        order_id, include_finance_details=can_view_finance_flags
    )

    if order is None:
        flash("Order not found.", "danger")
        return redirect(url_for("admin_orders"))

    finance_flags = []
    if can_view_finance_flags:
        discountable_total = sum(
            max(
                0.0,
                float(item["quantity"] or 0) * float(item["unit_price"] or 0)
                - float(item["line_discount"] or 0),
            )
            for item in items
        )
        invoice_discount = min(
            max(float(order.get("invoice_discount") or 0), 0.0),
            discountable_total,
        )
        for item in items:
            quantity = float(item["quantity"] or 0)
            if quantity <= 0:
                continue
            line_after_discount = max(
                0.0,
                quantity * float(item["unit_price"] or 0)
                - float(item["line_discount"] or 0),
            )
            allocated_invoice_discount = (
                invoice_discount * line_after_discount / discountable_total
                if discountable_total > 0
                else 0.0
            )
            net_unit_price = (
                line_after_discount - allocated_invoice_discount
            ) / quantity
            current_wholesale = item.get("current_wholesale")
            if (
                current_wholesale is not None
                and float(current_wholesale) > 0
                and net_unit_price < float(current_wholesale) - 0.005
            ):
                finance_flags.append(
                    f"{item['product_id']}: net price is below current Wholesale "
                    f"({float(current_wholesale):,.2f} Ks)."
                )
            actual_base = (
                item.get("actual_base_snapshot")
                if item.get("actual_base_snapshot") is not None
                else item.get("current_actual_base")
            )
            if (
                actual_base is not None
                and net_unit_price < float(actual_base) - 0.005
            ):
                finance_flags.append(
                    f"{item['product_id']}: net price is below Actual Base "
                    f"({float(actual_base):,.2f} Ks)."
                )

    return render_template(
        "admin_order_detail.html",
        order=order,
        items=items,
        today=datetime.now().date().isoformat(),
        finance_flags=finance_flags,
        offline_stock_warning=bool(order.get("offline") and order.get("overstock")),
    )


@app.route("/admin/orders/<int:order_id>/invoice")
def admin_order_invoice(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    order, items = db.get_order(order_id)
    if order is None:
        flash("Order not found.", "danger")
        return redirect(url_for("admin_orders"))
    return render_template(
        "admin_invoice.html",
        order=order,
        items=items,
        business_profile=db.get_business_profile(),
    )


@app.route("/admin/orders/<int:order_id>/edit", methods=["GET", "POST"])
def admin_order_edit(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    order, items = db.get_order(order_id)
    if order is None:
        flash("Order not found.", "danger")
        return redirect(url_for("admin_orders"))
    if request.method == "POST":
        line_updates = []
        try:
            for item in items:
                item_id = item["id"]
                line_updates.append({
                    "id": item_id,
                    "quantity": request.form.get(f"quantity_{item_id}", ""),
                    "tier": request.form.get(f"tier_{item_id}", ""),
                    "discount": request.form.get(f"discount_{item_id}", "0"),
                })
            db.update_order_pricing(
                order_id,
                line_updates,
                request.form.get("invoice_discount", "0"),
                actor=session.get("admin_username", ADMIN_USERNAME),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_order_edit", order_id=order_id))
        flash(f"Order #{order_id} pricing updated.", "success")
        return redirect(url_for("admin_order_detail", order_id=order_id))
    return render_template(
        "admin_order_edit.html",
        order=order,
        items=items,
    )


@app.route("/admin/orders/<int:order_id>/payments", methods=["POST"])
def admin_order_payment_add(order_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.add_order_payment(
            order_id,
            request.form.get("amount", ""),
            request.form.get("paid_on", ""),
            request.form.get("method", "cash"),
            request.form.get("reference", ""),
            request.form.get("note", ""),
            actor=session.get("admin_username", ADMIN_USERNAME),
        )
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Payment recorded.", "success")
    return redirect(url_for("admin_order_detail", order_id=order_id))


@app.route(
    "/admin/orders/<int:order_id>/payments/<int:payment_id>/delete",
    methods=["POST"],
)
def admin_order_payment_delete(order_id, payment_id):
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response
    try:
        db.delete_order_payment(order_id, payment_id)
    except ValueError as exc:
        flash(str(exc), "danger")
    else:
        flash("Payment record removed.", "success")
    return redirect(url_for("admin_order_detail", order_id=order_id))


@app.route("/admin/orders/<int:order_id>/status", methods=["POST"])
def admin_order_status(order_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    new_status = request.form.get("status", "New").strip() or "New"
    try:
        db.update_order_status(order_id, new_status)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_order_detail", order_id=order_id))

    flash(f"Order #{order_id} marked as {new_status}.", "success")

    return redirect(url_for("admin_order_detail", order_id=order_id))


@app.route("/admin/orders/<int:order_id>/delete", methods=["POST"])
def admin_order_delete(order_id):

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    try:
        db.delete_order(order_id)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin_order_detail", order_id=order_id))

    flash(f"Order #{order_id} deleted.", "success")

    return redirect(url_for("admin_orders"))


# ------------------------
# Excel export (download current prices / price history as real .xlsx
# files - separate from /api/prices and /api/price-history, which serve
# live JSON for Power Query auto-refresh rather than a one-time download)
# ------------------------

@app.route("/admin/export/prices.xlsx")
def export_prices_excel():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    products = db.get_all_products()
    df = pd.DataFrame(products)

    if not df.empty:
        df = df.drop(columns=["id"], errors="ignore")

    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Product Catalog", index=False)
    buffer.seek(0)

    filename = f"gtm_prices_{datetime.now().strftime('%Y-%m-%d')}.xlsx"

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/admin/export/price-history.xlsx")
def export_price_history_excel():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    history = db.get_recent_price_changes(limit=1000000)  # effectively "all"
    df = pd.DataFrame(history)

    if not df.empty:
        df = df.drop(columns=["id"], errors="ignore")

    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Price History", index=False)
    buffer.seek(0)

    filename = f"gtm_price_history_{datetime.now().strftime('%Y-%m-%d')}.xlsx"

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/admin/catalog-audit", methods=["GET", "POST"])
def admin_catalog_audit():
    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    db_duplicates = db.get_duplicate_product_ids_in_db()
    local_issues = []
    for norm, info in sorted(db_duplicates.items()):
        values = sorted(dict.fromkeys(str(v) for v in info["values"]))
        local_issues.append(
            {
                "id": norm,
                "count": info["count"],
                "values": values,
                "message": f"{norm} appears {info['count']} times in the local DB; keep one row and remove the rest.",
            }
        )

    audit_issues = []
    cleaned_df = pd.DataFrame()

    if request.method == "POST" and "audit_excel" in request.files:
        file = request.files["audit_excel"]
        if file and file.filename:
            fd, temp_path = tempfile.mkstemp(suffix=".xlsx")
            os.close(fd)
            try:
                file.save(temp_path)
                df = pd.read_excel(temp_path, sheet_name="Product Catalog")
                if "Product ID" not in df.columns:
                    audit_issues.append({"id": "file", "message": "The sheet is missing the Product ID column."})
                else:
                    cleaned_df = db.build_cleaned_catalog_frame(df)
                    duplicates = db.detect_duplicate_product_ids(df.to_dict(orient="records"))
                    for norm, info in sorted(duplicates.items()):
                        audit_issues.append(
                            {
                                "id": norm,
                                "count": info["count"],
                                "values": sorted(dict.fromkeys(str(v) for v in info["values"])),
                                "message": f"{norm} appears {info['count']} times in the Excel file. Keep one row only.",
                            }
                        )
                    blank_rows = []
                    for idx, raw in enumerate(df.get("Product ID", []), start=2):
                        if raw is None or pd.isna(raw) or str(raw).strip() == "":
                            blank_rows.append(idx)
                    if blank_rows:
                        audit_issues.append(
                            {
                                "id": "blank",
                                "count": len(blank_rows),
                                "values": [str(v) for v in blank_rows[:10]],
                                "message": "Blank Product ID rows found in Excel. Fill or remove these rows before upload.",
                            }
                        )

                action = request.form.get("action")
                if action == "download_cleaned" and "Product ID" in df.columns and not df.empty:
                    buffer = BytesIO()
                    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
                        cleaned_df.to_excel(writer, sheet_name="Product Catalog", index=False)
                    buffer.seek(0)
                    filename = f"cleaned_catalog_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.xlsx"
                    return send_file(
                        buffer,
                        as_attachment=True,
                        download_name=filename,
                        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)

    return render_template(
        "admin_catalog_audit.html",
        duplicates=local_issues,
        audit_issues=audit_issues,
        cleaned_preview=cleaned_df.head(10) if not cleaned_df.empty else pd.DataFrame(),
        has_clean_preview=not cleaned_df.empty,
    )


# ------------------------
# Upload Excel (bulk import into the database)
# ------------------------

@app.route("/upload", methods=["GET"])
def upload_page():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    return render_template("admin_upload.html")


@app.route("/upload", methods=["POST"])
def upload():

    redirect_response = require_admin()
    if redirect_response is not None:
        return redirect_response

    if "excel" not in request.files:

        flash("No file selected.", "danger")

        return render_template("admin_upload.html")

    file = request.files["excel"]

    if file.filename == "":

        flash("No file selected.", "danger")

        return render_template("admin_upload.html")

    fd, temp_path = tempfile.mkstemp(
        suffix=".xlsx"
    )

    os.close(fd)

    upload_result = None

    try:

        file.save(temp_path)

        valid, error = validate_excel(
            temp_path
        )

        if not valid:

            os.remove(temp_path)

            flash(error, "danger")

            return render_template("admin_upload.html")

        shutil.move(
            temp_path,
            EXCEL_FILE
        )

        before_id = db.get_latest_activity_id()
        current_user = current_staff_user()
        actor = current_user["display_name"] if current_user else "catalog upload"
        row_count, reused_id_warnings = db.import_excel_into_db(
            EXCEL_FILE, replace=True, actor=actor
        )
        notify_activity_since(before_id)

        flash(
            f"Catalog uploaded successfully ({row_count} products).",
            "success"
        )

        # Flag (don't block) any Product ID in this upload that previously
        # belonged to a different, now-deleted product - that product's
        # old notifications/price history will now display as this new
        # product's, which is usually a typo rather than intentional.
        for warning in reused_id_warnings:
            flash(warning, "warning")

        upload_result = {
            "products_imported": row_count,
            "reused_warnings": reused_id_warnings,
        }

    except Exception as e:

        if os.path.exists(temp_path):
            os.remove(temp_path)

        flash(str(e), "danger")

    return render_template("admin_upload.html", upload_result=upload_result)


@app.template_filter("cleannum")
def cleannum(value):
    """Format a number for display in a text input: '1500.0' -> '1500',
    but '1500.5' stays '1500.5'. Leaves blanks/None/non-numeric untouched."""

    if value is None or value == "":
        return value

    try:
        as_float = float(value)
    except (TypeError, ValueError):
        return value

    if not math.isfinite(as_float):
        return value

    if as_float == int(as_float):
        return str(int(as_float))

    return str(as_float)


@app.template_filter("sqlitedatetime")
def sqlitedatetime(value):
    """Format a SQLite CURRENT_TIMESTAMP string ('2026-07-23 09:12:01')
    for display. Distinct from datetimeformat, which expects a Unix
    timestamp (used for the Excel file's mtime) - these are not
    interchangeable."""

    if not value:
        return "-"

    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%b %d, %Y %I:%M %p")
    except (ValueError, TypeError):
        return value


@app.template_filter("datetimeformat")
def datetimeformat(value):

    if value is None:
        return "-"

    return datetime.fromtimestamp(value).strftime("%b %d, %Y %I:%M %p")


@app.template_filter("timeago")
def timeago(value):
    """Format a SQLite CURRENT_TIMESTAMP string ('2026-07-23 09:12:01')
    as a human-readable relative time like '2h ago', 'yesterday', '3d ago'.
    Empty/None input returns an empty string so templates can use it
    conditionally."""

    if not value:
        return ""

    try:
        changed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return ""

    now = datetime.now()
    diff = now - changed
    seconds = int(diff.total_seconds())

    if seconds < 0:
        return "just now"
    if seconds < 60:
        return "just now"

    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"

    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"

    days = hours // 24
    if days < 2:
        return "yesterday"
    if days < 7:
        return f"{days}d ago"
    if days < 30:
        weeks = days // 7
        return f"{weeks}w ago"
    months = days // 30
    return f"{months}mo ago"


# ------------------------
# Run
# ------------------------

if __name__ == "__main__":

    app.run(
        debug=True
    )
