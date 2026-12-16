# GTM Catalog — Project Structure and System Guide

This document describes the repository as it exists in the current
workspace. It is intended to give a new developer or AI assistant enough
context to understand the application, trace a feature through its layers,
and avoid breaking important data and offline behavior.

## 1. System at a glance

This is a Flask application for a product catalog, price lookup, product
image gallery, and field-sales order capture. SQLite is the operational
source of truth. Excel is an import/export format, not the database used
to serve requests.

```text
Browser / installed PWA
  ├── Flask/Jinja pages and JSON endpoints (app.py)
  ├── browser JavaScript (static/js/)
  ├── service worker and Cache Storage (static/sw.js)
  └── local/session storage for cart, filters, and notification read state
             │
             ├── SQLite database (db.py -> gtm_catalog.db)
             ├── Product image files (static/product-images/)
             └── Web Push provider (push.py -> pywebpush)
```

### Main user-facing areas

- **Staff sign-in (`/login`)**: shared entry point for the configured
  owner login and staff accounts. Anonymous requests for `/` redirect here.
- **Private catalog (`/`)**: searchable/filterable product list, price/status
  information, copy-price action, and order-cart controls.
- **Product detail (`/product/<slug>`)**: permission-gated product image,
  description, prices, and the same copy/order controls.
- **Gallery (`/gallery`, `/gallery/<category>`)**: permission-gated visual browser
  with category collages, image tiles, a full-screen swipe viewer, and
  offline page/image support. It is browsing-only; the List and detail
  pages are the order-entry surfaces.
- **Order submission (`/order/submit`)**: staff-gated endpoint used by
  signed-in sales reps using the browser/PWA cart; server validates the rep and obtains
  current prices from SQLite.
- **Offline field sales (`/api/mobile/*`)**: reps can sign in to the
  catalog PWA, download a price snapshot, save encrypted orders and
  standalone outlet visits while offline, and explicitly sync them when
  connected. `/api/mobile/way-plan` returns only the authenticated rep's
  current team route, weekday areas, fuel, and Sunday next-week preview.
- **Outlets (`/admin/outlets`)**: admin-managed outlet profiles, areas,
  shop type, aliases, linked order history, and field visit history.
  Offline capture can match aliases and requires an explicit choice when
  a name maps to multiple outlets. The directory flags exact normalized
  name/alias collisions and opted-in GPS pins within the configurable
  proximity radius for manual
  review. Suggestions can be dismissed/restored; a selected source can be
  merged into a canonical outlet while preserving order, visit, alias, and
  source profile history. Staff can reset an outlet's learned map pin
  without deleting visit GPS history. Outlet settings also retain an optional
  office pin; visits captured within 20 meters of it are not logged or used
  to learn an outlet pin.
- **Sales areas (`/admin/areas`)**: manage the named area directory.
  Mobile catalog responses combine these names with areas already used by
  outlets, so removing a directory entry never erases outlet history.
- **Sales report (`/admin/sales-report`)**: date- and rep-filtered order
  totals, status counts, per-product quantities, daily activity, field
  visits by rep/type, distinct outlets visited, and order-linked visits.
- **Daily snapshot (`/admin/daily-file`)**: date-filtered operations workbook
  for orders, deliveries, payments, receipts, current stock, open purchase
  requests, expenses, cashbox figures, and outstanding invoices. The finance
  payments sheet includes customer receipts, settlement payments, and direct-
  purchase prepayments not yet transferred to a settlement. Finance
  users receive finance sheets; inventory/purchasing staff receive only
  assigned-location data. Current stock and outstanding balances are labeled
  as generation-time views.
- **Sales analysis (`/admin/analysis`)**: finance-gated ranked outlet
  purchases by shop type, visit frequency, all-time and monthly product
  demand, product profit, and expense categories. Demand excludes cancelled
  orders and nets checked returns; profit uses fulfilled orders and saved
  Actual Base snapshots with an explicit current-cost fallback.
- **Finance (`/admin/finance`)**: period-based sales and estimated-margin
  review, operating-expense entry with reusable custom categories, and
  expense edit/delete actions. Expense changes are recorded in the finance
  audit feed; future-dated expenses are rejected.
- **Admin (`/admin/...`)**: permission-gated catalog, inventory, order,
  finance, delivery GPS discrepancy review, staff-account, and
  role/permission management. Owners can set the shared accent palette for
  catalog and control-center buttons, navigation, highlights, and surfaces at
  `/admin/theme`; the selection is stored in `business_settings`.
  Finance staff can review open orders affected by rising Actual Base costs
  and mark product cost changes for selling-price review at `/admin/at-risk`.
- **Team announcements (`/admin/announcements`)**: authorized staff can read
  pinned and recent notices; opening the feed records the reader-specific
  read state and clears the unread badge. Communications managers publish,
  pin, and delete notices. Sales reps continue to receive notices through the
  authenticated mobile feed.
- **Capital and loans (`/admin/capital/...`)**: finance-permission-gated
  owner/share capital records, receivables (loans given), payables (loans
  taken), simple-interest tracking, repayment history, and optional payable
  links to matching capital contributions. Their dated cash movements also
  appear in the Money book and daily cashbox.
- **Sales-team attendance (`/admin/attendance`)**: staff with attendance-view
  access can review daily mobile check-ins. Owners can configure office hours,
  add/remove holidays that block check-in, and add/edit/delete rep attendance
  notes. Late minutes are snapshotted at check-in and are not recalculated
  when office hours later change.
- **Sales Way Plan (`/admin/ways`)**: team managers configure six weekday
  route-area cells, fuel amounts, a four-week team rotation, and its Monday
  cycle anchor. Reps are assigned to a team on the Sales Team form; mobile
  self-orders are routed only when the outlet area, weekday Way, rotation,
  and active rep are each unique. Ambiguous or missing matches remain
  unassigned. Daily assignment snapshots are available at
  `/admin/way-history`.
- **Leader prices (`/admin/leader-prices`)**: separately permissioned sales
  leaders can view Base Price and margins against Retail/Wholesale. Actual
  Base and B2C fields are not queried for this view; owners can disable
  access through the page's access control.
- **Printer setup (`/admin/printers`)**: save per-user, per-device printer
  names, connection hints, default choices, and A4/A5/thermal paper widths.
  The browser remains responsible for printer discovery, pairing, and print
  dialog selection.
- **Business profile (`/admin/business-profile`)**: manage business name,
  address, phone numbers, and invoice/settlement payment and thank-you text.
  The profile is stored in `business_settings` and appears on printed invoices
  and supplier settlements.
- **Guided Ask (`/admin/ask`)**: finance-permission-gated, read-only guided
  answers for today's submitted/fulfilled sales, month-to-date estimated
  margin and expenses, outstanding/oldest invoices, and open orders affected
  by rising costs, pending purchase/return/handover checks, outlets without
  orders for 30+ days, open-order stock demand, today's money flow, plus
  selected-product market price, supplier purchase history, and current-cost
  context. Answers link to their source reports; margin is labeled as an
  estimate based on current cost data and never changes catalog prices.
- **Profit & Loss (`/admin/profit`)**: finance-permission-gated month, year,
  month-range, and date-range reports for fulfilled sales, checked returns,
  Actual/Base cost and margins, expenses, checked purchase extras, invoice
  payments, supplier settlements, loan interest, current receivables, and
  representative totals. New order lines snapshot both Actual Base and Base
  Price; older rows use current costs and are identified as fallbacks.
- **Updates & Status**: private catalog modal showing the activity feed,
  service-worker version, last offline sync, push subscription toggle,
  and a force-refresh action.

## 2. Important data and behavioral rules

1. **SQLite is live data.** `gtm_catalog.db` is the working database.
   The uploaded `uploads/sale_price_catalog.xlsx` is the most recent
   import file/template, not the source read on every page request.
2. **Product ID has two forms.** The stored/business ID is commonly
   `GTM - 0001`; public URLs and image filenames strip spaces to
   `GTM-0001`. Lookups are case-insensitive and space-insensitive.
3. **Internal product PK is not Product ID.** `products.id` is used in
   admin routes and in client cart rows. `product_id` is the external
   catalog identity.
4. **Generated IDs are monotonic.** `id_counter` reserves IDs and is
   repaired against IDs in products and retained history. Viewing the
   add form uses `peek_next_product_id()` (does not consume an ID);
   actual creation uses `get_next_product_id()`.
5. **Reusing an OOS Product ID is a new product generation.**
   `reuse_product_id()` increments `products.generation` and logs a
   replacement event. Activity and price history are intended to be
   scoped to `(product_id, generation)` for the current product.
6. **Order prices are server-authoritative.** The browser cart may keep
   price/name snapshots for display, but only sends internal product PK
   and quantity. `db.create_order()` reads current prices from SQLite.
7. **Order history is snapshot-based.** Orders store a rep label, the
   captured outlet name and, when resolved, an `outlet_id`. Order items
   store business ID, name, unit prices, quantity, and line totals at
   order time. Offline order prices use an immutable catalog snapshot.
8. **Product images are files, not blobs.** The canonical image file is
   `static/product-images/<NORMALIZED-ID>.webp`; generated gallery
   thumbnails live under `static/product-images/thumbnails/`. The DB
   `has_image` field is metadata; routes also resolve the file on disk.
9. **Staff authentication and rep authentication are separate.** Staff
   sessions use `staff_users` and `roles`/`role_permissions`; the existing
   configured owner credentials remain a full-access compatibility login.
   Staff and shop password login attempts, plus shop passkey begins, are
   throttled per username and IP with scoped, hashed keys in
   `auth_login_attempts`; successful authentication clears that scoped counter.
   Optional staff team and department labels do not affect role permissions.
   The online browser cart requires staff access and validates the selected
   active rep. The offline-ready PWA's `/api/mobile/*` APIs continue to use
   rep bearer tokens.
10. **Catalog data is private.** `/`, product/gallery pages, `/api/prices`,
    product image files, and browser order submission require an active
    staff session with the relevant permission. The service worker keeps
    offline catalog caches and the browser cart during logout.
    Authenticated mobile API requests bypass Cache Storage. Static asset
    changes require coordinating the service-worker cache version and
    precache list.

## 3. Repository map

### Python application

| File | Responsibility |
|---|---|
| `app.py` | Flask initialization, staff authentication/permission enforcement, request validation, image route helpers, all page/API/admin routes (including the catalog updates page), Excel upload/export, and Jinja filters. Calls `db.py` for SQLite access, `services.py` for reusable image operations, and `push.py` for notifications. |
| `db.py` | SQLite schema creation/migrations and every database read/write. On startup, recognizes the alternate SKU/name database schema, backs it up, preserves incompatible source tables under `source_v1_*`, and migrates products, price history, users/roles, outlets, and stock into the catalog schema. Stores the owner-selected UI theme in `business_settings`. Returns product dictionaries in the legacy title-case format expected by templates and `/api/prices`. |
| `cashbook.py` | Finance-permission Blueprint for money movements, opening balances, daily cash counts, denomination capture, dual verification, and finance audit events. |
| `capital.py` | Finance-permission Blueprint for capital contributions, loans given/taken, simple-interest repayment tracking, finance audit events, and cashbook movement records. |
| `services.py` | Shared product-form validation and reusable image validation, WebP conversion, persistence, deletion, and thumbnail generation. |
| `push.py` | Sends Web Push payloads to stored browser subscriptions; prunes malformed/expired subscriptions and batches multiple changes into one notification. |
| `config.py` | Resolves app paths, upload/image limits, database path, required Excel headers, and authentication/VAPID configuration. It reads `GTM_*` environment variables where supported. **Do not copy credential/key values into this document or source-control.** Configure secrets for the deployment environment. |
| `generate_vapid_keys.py` | One-time utility that prints a VAPID key pair for environment/deployment configuration. Rotating keys invalidates existing browser push subscriptions. |
| `conftest.py` | Adds the repository root to `sys.path` so pytest can import the top-level modules. |
| `requirement.txt` | Python dependencies: Flask/Gunicorn, pandas/openpyxl, Pillow, Web Push/VAPID/cryptography packages, Werkzeug, and pytest. The manifest is singular (`requirement.txt`). |
| `python_scripts/compress_img.py` | Standalone local image-batch compressor. Its source/output folder is hard-coded to a Windows path; it is not part of the Flask upload pipeline. |

There is no `backup_db.py` in the current repository inventory, despite
older handoff text describing one. Database backup files currently present
under `backups/` are local runtime artifacts.

### Templates

All HTML views extend `templates/base.html` unless otherwise noted.

| Template | Used for |
|---|---|
| `base.html` | Shared document shell, PWA metadata, Bootstrap/font/CSS includes, flash messages, permission-filtered admin sidebar, owner/staff account menu for settings and session actions, mobile workspace return-to-catalog bar, shared catalog JavaScript, and service-worker registration. |
| `index.html` | Private List/catalog view: category rail, search/sort/status filters, product cards, prices, price-change badges, copy action, per-card quantities, desktop order summary, fixed navigation, responsive cart summary, back-to-top control, and link to catalog updates. Loads order, precache, and status scripts. |
| `catalog_updates.html` | Permission-protected catalog activity page with grouped summary, full update feed, pagination, and device/app settings. |
| `product_detail.html` | Public product detail card, optional image/placeholder, description, price/status, copy/order controls, shared tab bar and order modal. |
| `product_not_found.html` | Friendly 404 page for a product URL that no longer resolves. |
| `gallery.html` | Gallery Level 1: searchable category cards with image collages, product and OOS counts, shared tab bar/modal. |
| `gallery_category.html` | Gallery Level 2: paginated category image grid, search/status filters, full-screen swipe viewer markup, shared tab bar/modal. |
| `_glass_tabbar.html` | Shared public List/Gallery/Cart/Admin navigation. List and Gallery selection also drive the stored preferred landing mode. |
| `_order_modal.html` | Shared cart/order dialog, rep dropdown, outlet entry, totals, item controls, status/error messages, and authenticated rep recent-order history. |
| `login.html` | Staff sign-in form for configured-owner and staff accounts, with password visibility toggle. |
| `logout.html` | Clears private PWA caches before redirecting to sign-in. |
| `admin_users.html` | Create, edit, disable, and reset passwords for staff accounts. |
| `admin_roles.html` | Create roles and edit permission assignments. |
| `admin_theme.html` | Owner-only selection of the shared catalog and control-center accent palette. |
| `access_denied.html` | Signed-in state for accounts with no enabled workspace permission. |
| `admin.html` | Admin overview: today's order stats, catalog health, quick links, recent orders, source-file status, exports/audit/bulk-image actions, and thumbnail-cache clearing. |
| `admin_products.html` | Product table with client-side search/status filtering and Edit/Image/Delete actions. |
| `admin_images.html` | Image library table, image summary cards, search and has/missing-image filters. |
| `product_form.html` | Add/edit product fields, categories, optional image upload, Product ID generation/reuse picker, edit-only price history chart/table, and client-side numeric/category UI. |
| `product_image_form.html` | Focused per-product image replace/delete form. |
| `admin_upload.html` | Excel import instructions for the standard Product Catalog and bilingual GTM Stock worksheet, warehouse stock reconciliation notes, audit/export links, and import warnings. |
| `admin_upload_images.html` | ZIP image upload rules and per-file processing results. |
| `admin_catalog_audit.html` | Duplicate Product ID checks for SQLite and an uploaded workbook, cleaned preview, and cleaned-workbook download. |
| `admin_reps.html` | Managed sales-rep list with team, active status, mobile-account/session state, and edit, session-revoke, and delete actions. |
| `rep_form.html` | Add/edit sales rep code/name/team, active toggle, and optional mobile username/password. |
| `admin_ways.html` | Edit route areas and fuel by weekday, team list, four-week rotation, and cycle anchor. |
| `admin_way_history.html` | Filter and review daily Way/team/rep assignment snapshots. |
| `admin_leader_prices.html` | Permission-gated Base Price and Retail/Wholesale margin view, with an owner-controlled access switch. |
| `admin_printers.html` | Per-device printer preferences and paper-size setup; actual device connection remains in the browser/OS. |
| `admin_attendance.html` | Daily rep check-in roster with late status, holiday management, and owner-managed attendance notes. |
| `admin_attendance_settings.html` | Owner-only office-hour configuration for classifying future mobile check-ins. |
| `admin_orders.html` | Order list, date filter, summary statistics, per-rep totals, view/delete actions, mobile price-review flags, and scheduled Way/visit details. |
| `admin_order_detail.html` | One order's rep/outlet/time/status, line snapshots/totals, mobile price-review metadata, and status update form. |
| `admin_deliveries.html` | Delivery assignment board, per-line stock-aware assignment, cash-handover verification, and GPS review link/count. |
| `admin_delivery_gps_review.html` | Configurable delivery GPS mismatch threshold, rep/date filters, sale/outlet-to-delivery distance review, map links, and review markers. |
| `admin_notifications.html` | Permission-scoped operational alerts, recent order edits, and a per-staff unread-order-change count. |
| `admin_outlets.html` | Outlet directory, order-derived sales/visit summary, new outlet form, duplicate review/dismiss/restore, and merge controls. |
| `admin_areas.html` | Manage the named sales-area directory used by mobile forms. |
| `admin_outlet_detail.html` | Outlet profile editing, alias management, merged-source audit history, learned-pin reset, linked visits, and recent orders. |
| `admin_outlet_location_settings.html` | Configurable duplicate-proximity radius and optional office reference coordinates. |
| `admin_sales_report.html` | Date/rep-filtered submitted/fulfilled totals, performance by rep, product activity, and daily order totals. |
| `admin_inventory.html` | Location-filtered product balances and movement ledger, manual receipt/issue, location creation, and atomic inter-location transfers. |
| `admin_stock_counts.html` | Draft/approved physical-count history and location-specific count creation. |
| `admin_stock_count_detail.html` | Snapshot quantities, physical-count entry, variance review, and final approval/reconciliation controls. |
| `admin_audit.html` | Owner-only combined audit feed for catalog changes, order edits, stock movements and finance actions, with filters and handled status. |
| `admin_expiry.html` | Past/near-expiry batches with remaining tracked quantities by location; shows receipt and current quantity. |
| `admin_users.html` | Staff account, role, team and department assignment management. |
| `admin_departments.html` | Create/delete department labels without changing staff roles. |
| `admin_money.html` | Account opening balances, movements, and linked daily cashbox. |
| `admin_cashbox.html` | Monthly cashbox summary and closure status. |
| `admin_cashbox_day.html` | Daily movements, cash count/denominations, discrepancy reason and second-person verification. |
| `admin_finance.html` | Period-filtered finance report and operating-expense list with custom categories and edit/delete controls. |
| `admin_expense_edit.html` | Finance-permission-gated operating-expense editor. |
| `admin_daily_file.html` | Date picker for a role- and location-scoped daily operations workbook. |
| `admin_insights.html` | Monthly estimated margin/expenses, top-margin products, and outstanding delivered invoices. |
| `admin_receivables.html` | Outlet-grouped fulfilled-invoice balances, aging from the due date when set (otherwise order date), payment collection, due-date management, payment promises, and manually logged contact reminders. |
| `admin_capital.html` | Finance-only owner/share contribution register with contributor, purpose, payment-method, deletion checks, and audit attribution. |
| `admin_loans.html` | Finance-only receivable/payable registers with simple-interest balances, due dates, loan source, and optional payable-to-capital links. |
| `admin_loan_detail.html` | Loan terms and repayment history, principal/interest validation, chronological repayment controls, and audit attribution. |
| `admin_tax.html` | Configurable monthly sales-tax estimate; informational estimate only. |
| `admin_market_prices.html` | Product-linked market/supplier buy or sell price notes with date, source, and author. |
| `admin_backups.html` | Owner-only backup list, verified backup creation/download, and confirmed restore flows. |
| `admin_purchases.html` | Supplier purchase-order list, receipt progress, and estimated order values. |
| `admin_purchase_order_form.html` | Supplier details and multi-product order creation. |
| `admin_purchase_order_detail.html` | Ordered/received quantities, partial receipt and optional per-batch expiry entry, and unreceived-order cancellation. |
| `admin_buy_list.html` | Open-order demand grouped by supplier, offset by stock and existing requests. |
| `admin_purchase_requests.html` | Demand/direct supplier-request list and type filters. |
| `admin_purchase_request_form.html` | Direct or demand-driven request creation without client-supplied prices. |
| `admin_purchase_request_detail.html` | Request editing, merging, cancellation/closure, and PO linking/creation. |
| `admin_buy_flow.html` | Request-to-purchase-order progress, receipt, and finance-check links. |
| `admin_settlements.html` | Finance-checked purchase orders ready for settlement and settlement history. |
| `admin_settlement_detail.html` | Actual-cost settlement figures, supplier returns, adjustments, and status transitions. |
| `admin_settlement_print.html` | A5 supplier settlement print/PDF view. |

### Browser assets

| File | Responsibility |
|---|---|
| `static/js/app.js` | Compatibility shim only; the catalog behavior was split into other scripts. |
| `static/js/catalog-filters.js` | Catalog search/category/status filtering, sorting (recent/price/name), copy-price action, catalog event binding, and safe no-op behavior on pages without the catalog grid. Exposes functions used by inline template handlers. |
| `static/js/catalog-state.js` | Saves/restores catalog search, sort, category, status, and scroll position in `sessionStorage`. Gallery reuses the same key for search/status continuity. |
| `static/js/price-badges.js` | Converts price-change timestamps/direction into readable age text, arrows, and age color classes. |
| `static/js/order.js` | Persistent localStorage draft cart; quantity controls; cart modal and desktop summary; rep/outlet validation; idempotency key; online POST to `/order/submit`; dispatches signed-in reps to the encrypted offline-capable flow. |
| `static/js/offline-orders.js` | Authenticated rep sign-in; AES-GCM encrypted IndexedDB vault for bearer token, catalog snapshot, orders, standalone visits, delivery assignments/outcomes, and handovers; outlet matching and optional GPS; explicit retry-safe sync. HTTPS and Web Crypto are required. Encryption protects stored data at rest, not against same-origin script compromise or a compromised device. |
| `static/js/language.js` | Persistent English/Myanmar/Chinese selector and local UI translation for common catalog and admin actions; leaves marked user-entered content unchanged and translates dynamic UI additions. |
| `static/js/admin.js` | Excel upload box drag/drop, filename display/extension check, and submit spinner. It targets the upload-page form markup. |
| `static/js/gallery.js` | Stored List/Gallery preference and root redirect; category filtering; category-page search/status filtering and shared catalog-state persistence; viewer slide building, navigation, history/back-button close, and swipe gesture. |
| `static/js/precache.js` | After catalog load, fetches `/api/prices` and `/api/product-images`, then pre-caches missing product pages, image files, `/gallery`, and category pages into dedicated buckets with concurrency capped at five. Displays progress and records the last successful sync in localStorage. |
| `static/js/status.js` | Service-worker version request over `MessageChannel`; unread bell dot and last-seen marker; catalog updates summary/feed rendering and cursor pagination; push subscribe/unsubscribe UI; last-sync display; cache-clearing force refresh. |
| `static/sw.js` | PWA service worker, current static cache version `gtm-catalog-v46`, private catalog/API and separate product-page/image/gallery cache buckets, request routing/offline strategies, authenticated mobile API cache bypass, version messaging, and push notification display/deep links. |
| `static/manifest.json` | Installable PWA name, start URL/scope, display mode, theme/background, orientation, and icon references. |
| `static/css/style.css` | Legacy/general styles for the earlier catalog design and shared components. |
| `static/css/admin.css` | Legacy admin component/layout styles. |
| `static/css/ui-reboot.css` | Current final design-system layer: shared tokens/base, public catalog and updates page, settings menus, gallery/product details, dialogs/status panels, admin workspace, responsive breakpoints, and reduced-motion handling. Loaded after legacy styles to override them. |
| `static/icon-192.png`, `static/icon-512.png` | PWA/app and push-notification icons. |

### Runtime and local data

- `gtm_catalog.db`: SQLite operational database. It is ignored by Git.
- `uploads/sale_price_catalog.xlsx`: most recent uploaded import workbook.
  The `uploads/` directory is ignored by Git.
- `backups/*.db`: local SQLite snapshots currently present; ignored by Git.
  A one-time `pre_catalog_schema_migration_*.db` snapshot is made before
  converting a replacement database with the alternate SKU/name schema.
  Incompatible order/chat/delivery tables remain preserved as `source_v1_*`
  tables; they are not yet exposed by this app's legacy order screens.
- `static/product-images/`: real product images and generated thumbnail
  folder. The whole product-image directory is ignored by Git; deploy and
  back it up separately from tracked code.
- `.gitignore`: excludes the database, uploads, backups, product images,
  configuration, logs, caches, and a named local token file. Keep
  operational data/secrets out of commits.
- `md/PROJECT_HANDOFF.md`: older continuity handoff; useful for design
  history and known gotchas, but some details are stale.
- `md/gtm_catalog_project_path.md`: older, longer handoff/history. It
  currently contains unresolved Git conflict markers; treat it as
  historical notes, not authoritative executable configuration.

## 4. Database schema and relationships

`db.init_db()` creates tables and applies additive migrations at app
startup. It also detects the alternate SKU/name database schema, creates a
local pre-migration backup, retains incompatible tables with a `source_v1_`
prefix, and migrates its catalog, price changes, user accounts/roles,
outlets, and main stock balances. The prior order, delivery, chat, count,
and supplier-return tables stay preserved but are not yet shown in the
legacy screens. SQLite access is centralized in `db.py`.

| Table | Purpose and important fields |
|---|---|
| `products` | Catalog rows. `id` is the internal autoincrement PK; `product_id` is the unique business ID; remaining fields include name, UPC, unit, retail/wholesale prices, category/status, `generation`, description, supplier, and `has_image`. |
| `price_history` | Append-only retail/wholesale price changes keyed by business Product ID and generation, with old/new values, timestamp, and source (`manual` or import source). |
| `activity_log` | Unified public notification/activity rows: product added/replaced, price changed, out of stock, back in stock. Has Product ID, generation, name, details, source, and timestamp. Current-feed queries join to the current product generation. |
| `id_counter` | One-row, monotonically increasing `next_number` for auto-generated GTM IDs. |
| `sales_reps` | Admin-managed rep `code`, `name`, team, and active flag. Mobile login adds nullable `mobile_username`, Werkzeug `mobile_password_hash`, and SHA-256 `mobile_token_hash`; API reads do not return password/token hashes. Active reps with mobile credentials can be assigned delivery work. |
| `orders` | Order header: rep label, outlet name and optional `outlet_id`, status, retail/wholesale totals, timestamp, optional payment `due_date`, browser `idempotency_key`, mobile `rep_id`, `client_order_id`, `catalog_snapshot_id`, `price_mismatch`, offline `overstock` review flag, `sync_received_at`, optional `delivery_rep_id`, and optional Way team/Way/visit-date snapshots for routed self-orders. |
| `way_areas`, `way_rotation`, `way_settings` | Editable Way/day areas and fuel; team-to-Way assignments for four rotating weeks; and configured teams plus the Monday cycle anchor. |
| `way_assignment_snapshot` | Daily snapshot of assigned Way, cycle week, and active rep labels per team for Way history. |
| `printer_profiles` | User/device-scoped printer metadata and print-paper preferences; no hardware credentials are stored. |
| `order_items` | Order line snapshots: order ID, product identity/name, unit retail/wholesale, Actual Base at order time, quantity, line totals, and the internal `product_pk`/generation snapshot used to post delivery stock safely. Legacy lines are linked only when a generation-1 product identity is unambiguous; historical cost is backfilled only from recorded price history. |
| `order_risk_marks` / `price_review_marks` | Finance review acknowledgements for order-line cost risk and product cost changes. Acknowledgements retain the Actual Base value they reviewed, so a later cost increase reopens the item. |
| `order_payments` | Appendable customer payment records attached to an order, including amount, paid date, method, reference, note and staff actor; the cashbook derives customer-payment lines from these records. |
| `order_payment_promises` | Collection promises attached to fulfilled invoices, with promised date/amount, note, and staff actor. |
| `order_collection_reminders` | Manually logged collection contacts with date, channel, note, and staff actor; records activity but does not send SMS/email. |
| `outlets` | Structured customer identity with name, area, note, shop type, optional credit limit/GPS fields, and timestamps. Historical free-text orders are linked on the first schema migration when identity is unambiguous. |
| `areas` | Admin-managed mobile area names; mobile area lists also include distinct areas currently used by outlets. |
| `outlet_aliases` | Alternate outlet spellings used for offline and online order matching. Collisions across outlets are allowed but never guessed automatically. |
| `outlet_merge_log` | Source outlet profile snapshots and actor/time records for reviewed merges into a surviving outlet. |
| `outlet_duplicate_decisions` | Reversible "mark as separate" decisions for outlet pairs, with staff actor/time. |
| `outlet_visits` | Order-linked and standalone field visits, with rep identity, visit type/time, optional note and consented GPS coordinates/accuracy. Standalone mobile retries are unique by `(rep_id, client_visit_id)`. |
| `catalog_snapshots` | Immutable JSON product-and-outlet payloads keyed by SHA-256 `snapshot_id`. Mobile orders resolve prices against the saved product payload, not client-supplied prices. Snapshots must be retained while offline devices may still have queued orders against them. |
| `push_subscriptions` / `push_delivery_history` | Attributed browser subscriptions and per-device send outcomes. Endpoint URLs and encryption keys are excluded from monitoring views; legacy subscriptions remain labeled unassigned until refreshed after sign-in. |
| `team_announcements` / `team_announcement_reads` | Published staff notices and per-staff read timestamps used to compute unread badges; deleting a notice also removes linked read markers. |
| `stock_locations` | Classified warehouses, branches, and combined shop/warehouse locations with parent links, city, note, floor, and land/building dimensions. The existing global balance is migrated into the default Main warehouse. Assigning a parent grants inherited staff access to descendants; archived locations remain in historical records. |
| `stock_balances` | Current quantity per internal product row and stock location; updated in the same transaction as each inventory movement. |
| `stock_movements` | Append-only receipts/issues, paired location transfers, purchase receipts, delivery issues, returns, and approved-count adjustments. Stores product/location snapshots, signed quantity delta, balance after movement, reference, note, actor, and timestamp. |
| `stock_counts` / `stock_count_lines` | Draft/approved physical counts scoped to a location, with product identity and book-quantity snapshots. A count changes stock only when fully populated and approved; approval and ledger adjustments commit atomically. |
| `purchase_orders` / `purchase_order_items` | Supplier order header and line snapshots, destination location, ordered/received quantities, unit costs, status, invoice/reference, and creator. Partial receipts add stock through the same inventory ledger; cancelled/received order history is preserved. |
| `departments` | Staff department labels; deleting a department unassigns its users without changing role permissions. |
| `staff_users.team` / `staff_users.department_id` | Optional team label and nullable department assignment, kept separate from role authorization. |
| `staff_sessions` | Hashed server-side session tokens, owner/staff identity, browser/device labels, last-seen and expiry timestamps, and revocation state. Revocation invalidates the signed browser session on its next request. |
| `sales_reps.mobile_device_*` | Current single-active rep mobile session label, user-agent snapshot, start/last-seen timestamps; raw bearer tokens are never stored. |
| `shop_sessions` | Active outlet shop sessions with device names, user agents, last-use/expiry timestamps, and revocation state. |
| `staff_user_stock_locations` | Explicit location scope for each staff account. Existing non-owner/non-finance staff are seeded to Main once; new non-owner/non-finance accounts default to Main. Owners can change assignments, while owner/finance roles retain all-location access. |
| `auth_login_attempts` | Per-scope username/IP failure counts and temporary lockouts for staff/shop password authentication and shop passkey starts; username and IP values are stored as hashes. Legacy attempt records are migrated once. |
| `purchase_receipt_batches` / `stock_batch_balances` | Per-receipt expiry and pack-factor snapshots, plus remaining base-unit quantities by location. Issues consume earliest-expiring batches first; transfers preserve batch identity; supplier-return cancellation restores its recorded batch allocations. |
| `money_entries`, `money_opening_balances`, `cashbox_days`, `cashbox_entries`, `finance_audit_log` | Money movements/openings, day cash reconciliation with denomination capture and dual verification, and finance audit records. |
| `supplier_settlement_payments` | Append-only partial/final supplier payments with method, date, reference, optional foreign-currency amount/rate, actor, and one-use submission token. Legacy paid settlements are migrated into a single history row. |
| `operating_expenses` | Dated operating expenses with custom category, amount, payment method, optional cash-denomination breakdown, note and creator; edits and deletions also write finance audit events. |
| `audit_review_state` | Owner-review markers keyed by source record; handling an item does not modify the source business event. |
| `business_settings` | Key/value settings for tax estimate rate, outlet duplicate radius, office coordinates, and delivery GPS mismatch threshold. |
| `market_price_notes` | Product-linked observed buy/sell prices with market, date, source, note, author and timestamp. |
| `purchase_requests` / `purchase_request_lines` | Demand/direct supplier requests and product snapshots, including cancelled quantities. Purchase-order header/line links connect planned quantities to existing receiving and finance-check flows; request quantities never alter stock by themselves. |
| `purchase_request_shipments` / `purchase_request_shipment_lines` | Dated direct-request shipment records and quantities in transit. Shipment records do not post stock; linked purchase-order receipt remains the stock-posting step. |
| `purchase_request_line_cancellations` / `purchase_order_line_cancellations` | Reasoned, idempotent cancellation history for unreceived and unshipped direct-request quantities, including the linked PO lines reduced by each cancellation. |
| `purchase_request_adjustments` / `purchase_request_returns` | Direct-request financial adjustments and received-goods returns recorded before settlement; adjustments and stock-posted returns link into the corresponding PO settlement once prepared. |
| `delivery_assignments` | Append-only assignment/reassignment history, including stock source location; only one assignment per order is active at a time. Orders are assigned to active reps with configured mobile credentials. |
| `delivery_attempts` / `delivery_attempt_items` | Idempotent repeated delivered/failed field outcomes with rep, stock location, optional consented GPS, note, cash collected, and delivered product/quantity snapshots. Each successful attempt issues only its delivered quantities from the assigned location; the order stays assigned until complete, while a failed attempt cancels the undelivered balance without changing stock. |
| `delivery_gps_reviews` | Staff actor/time for delivery GPS discrepancies reviewed against the current configured threshold. |
| `delivery_handovers` / `delivery_handover_items` | Rep-declared cash handovers linked to the exact delivered cash collections, then verified with actual cash received, verifier, timestamp, and discrepancy preserved. Each collection can be included in only one handover. |

### Schema and history notes

- A partial unique index prevents duplicate nonblank Product IDs. A
  second unique index normalizes case and ordinary spaces to match lookup
  behavior.
- Reusing an OOS product updates its existing product row and increments
  generation, rather than creating a new PK. Product images are removed
  during this path. Old generation history is retained for audit.
- Manual price changes and import price changes write both
  `price_history` and `activity_log` through `_log_price_change()`.
- Stock transitions produce separate `out_of_stock` or `back_in_stock`
  activity events.
- Orders and line items are not live foreign-key snapshots of current
  product/rep labels; deleting or renaming a product/rep does not rewrite
  historical order content.
- Mobile snapshots include the internal product PK, product identity,
  order-time retail/wholesale values, status, and generation; the public
  API omits Supplier and generation. Sync flags `price_mismatch` when the
  current product is missing/replaced or its price/status/generation
  differs from the saved snapshot.
- One active bearer token is stored per rep; re-login replaces its prior
  token. Deactivation, credential changes, and mobile-account removal
  revoke the token. The rep's mobile username is case-insensitively
  unique.
- Product import's `replace=True` behavior marks products absent from the
  workbook as Out Of Stock, rather than deleting them.
- Inventory is separate from the catalog's editorial In Stock/Out Of Stock
  status. Receipts and issues update the ledger transactionally; issues
  cannot make a balance negative. Product rows with stock history cannot
  be deleted, and a discontinued ID cannot be reused while it has stock.
- A stock count snapshots all current products and book quantities for one
  selected location. Every product must have a finite, non-negative physical
  count before approval.
  Approval reconciles against the latest balance, writes immutable
  `count_adjustment` movements, and cannot be repeated or edited afterward.
- Submitting an order does not alter inventory. Only successfully delivered
  quantities are deducted, from the location selected for that delivery.
- Stock locations are independent; manual movements, atomic transfers,
  purchase receipts, physical counts, delivery issues, and linked returns
  use the selected/source location. Existing stock migrates to Main warehouse.
- Expiring purchase-batch balances are consumed earliest-expiry-first by
  issues/count reductions and are preserved across location transfers.
  Receipts without expiry, positive count adjustments, and good customer
  returns remain unallocated to an expiry batch.
- Supplier purchase orders can be created with multiple products and
  partial receipts. Each receipt updates the purchase line and stock ledger
  atomically; over-receipt is rejected. Orders with any received stock
  cannot be cancelled. Supplier returns, supplier settlements, and
  finance approval are handled separately: only fully received and
  finance-checked orders can enter settlement. Direct supplier requests can
  record pre-arrival payments; these appear immediately in cash reporting and
  transfer into the settlement payment ledger once the order is checked, so
  they are not counted twice. If prepayments cover the confirmed payable, the
  settlement is marked paid when supplier confirmation is recorded.
- The demand buy list uses open customer orders and allocates shared pack
  stock, existing supplier requests, and unreceived quantities before
  suggesting purchase quantities. Demand request quantities are revalidated
  transactionally; direct requests remain separate from stock movements.
- Requests can be edited, merged when supplier/type match, closed or
  cancelled under lifecycle constraints, and converted into purchase orders
  using server-side product costs. Existing matching purchase orders can be
  linked; their normal partial-receipt workflow updates the request and stock.
  Direct-request quantities that are unreceived and unshipped can be cancelled
  even after ordering; linked PO quantities are reduced in the effective
  remaining amount and kept in an append-only cancellation audit.
- Supplier settlements progress through draft, sent, confirmed, and paid.
  Figures use received quantity × Actual Base, subtract supplier returns,
  add a signed adjustment, and compare the result with invoice value.
  Sending snapshots the figures; supplier returns reduce stock immediately
  and can be removed only while the settlement is a draft. Direct requests can
  also record pre-settlement adjustments and received-goods returns against a
  linked PO; returns reduce stock immediately and both record types transfer
  into that PO's settlement without duplicating their effects.
- The configured Excel required headers include Base Price, B2C, and
  Supplier. `validate_pricing_rows()` contains additional cost/price
  validations, but the current `/upload` route does not call that helper.
  Do not assume those row-level checks are enforced by the upload path.

## 5. Python function map

### `app.py`

#### Startup and shared helpers

- `validate_excel(path)`: reads the `Product Catalog` sheet, checks
  required headers, rejects blank IDs, and rejects duplicate IDs after
  removing spaces and ignoring case.
- `login_required()`: returns whether the current request has an
  authenticated admin session.
- `require_admin()`: returns a redirect response to login when the
  session is not admin; otherwise returns `None`.
- `get_json_payload()`: returns a parsed JSON object or `{}` when the
  request body is absent, invalid, or not an object.
- `product_photo_slug()` / `build_product_image_filename()`: normalize
  business ID and form the canonical `.webp` filename.
- `is_allowed_image_file()` / `validate_image_size()`: validate uploaded
  image extension/MIME and configured byte limit.
- `compress_to_webp()`: resize to configured max width, flatten
  transparency onto white, and encode WebP.
- `generate_thumbnail()`: create/read the product's generated WebP
  thumbnail from the matching source image.
- `prepare_uploaded_product_image()`: validate an uploaded image and
  return compressed bytes plus canonical target filename.
- `save_product_image()`: save the prepared WebP image under its
  canonical name.
- `find_product_image()`: return the first matching static-relative
  image path across supported extensions, or `None`.
- `get_category_covers()`: choose up to four real image files for a
  gallery category and count all/OOS products in that category.
- `notify_activity_since(before_id)`: retrieve activity rows written
  after a snapshot and send them as one push batch.
- `product_form_to_dict(form)`: trim and convert submitted product form
  values to DB field names; invalid numeric values become zero.
- `product_record_to_db_payload(product, overrides=None)`: map a product
  row back into the database's snake_case write format.

#### Route inventory

The route table in §6 gives URL/method/auth. The handler responsibilities
are:

- `home()`: loads all products/categories/active reps and renders the
  List catalog.
- `product_detail(slug)`: resolves normalized business ID, renders
  details/image/reps, or returns a custom 404 page.
- `gallery_home()`: builds category collage/count data from products and
  renders Gallery Level 1.
- `product_thumbnail(product_id)`: serves cached thumbnail, generates
  it on demand, returns 404 if source image is missing, and logs/returns
  500 for generation errors.
- `gallery_category(category)`: validates category, clamps page number,
  slices category products, resolves their images, and renders Level 2.
- `api_prices()`: serializes all product dictionaries as JSON. This
  includes the DB `Supplier` field even though the public page does not
  display it.
- `api_product_images()`: returns only Product IDs with a resolvable
  image and the corresponding static-relative paths for precaching.
- `_sanitize_price_history_for_public_api(rows)`: selects only the
  explicitly allowed public history fields.
- `_format_activity_event(event)` / `_format_relative_time(timestamp)`:
  add human-readable event title/message/link/time for activity API
  responses.
- `api_price_history()`: returns public-safe history, optionally scoped
  to one `product_id`.
- `api_activity()`: returns activity feed, true latest ID, and
  cursor-pagination `has_more`.
- `api_activity_summary()`: groups a bounded activity batch by event
  type, with counts and up to five sample events per group.
- `api_push_public_key()`: exposes the VAPID public key needed by the
  browser; the public key is not the private signing key.
- `api_push_subscribe()` / `api_push_unsubscribe()`: validate/store or
  remove browser push subscriptions.
- `order_submit()`: validates rep/outlet/items, checks submitted rep
  against active rep labels, delegates price calculation and persistence
  to `db.create_order()`, and returns order ID and totals.
- `get_mobile_rep()`: extracts a bearer token, hashes it with SHA-256,
  and resolves only an active rep with a matching stored token hash.
- `api_mobile_login()`: validates username/password types, checks the
  admin-provisioned password hash and active rep status, generates a
  random bearer token, and stores only its SHA-256 hash.
- `api_mobile_catalog()`: requires a valid mobile bearer token and
  returns a public-safe catalog snapshot from `db.create_mobile_catalog_snapshot()`.
- `api_mobile_sync()`: authenticates rep, validates a batch of at most
  50 orders and each UUID/snapshot/outlet/time, then delegates each order
  to snapshot-priced `db.create_mobile_order()` and returns per-order
  results.
- `admin_outlets()` / `admin_outlet_detail()` /
  `admin_outlet_edit()` / alias handlers: admin-only outlet directory,
  profiles, alias management, linked orders, and order-derived visits.
- `admin_sales_report()`: validates a date range and optional historical
  rep label, then renders date-bounded performance summaries.
- `admin_inventory()` / `admin_inventory_movement()` /
  `admin_inventory_transfer()` / `admin_stock_location_create()`: display
  location-filtered stock and ledger, record manual movements, create
  locations, and atomically transfer stock between them.
- `admin_stock_counts()` / `admin_stock_count_create()` /
  `admin_stock_count_detail()` / `admin_stock_count_save()` /
  `admin_stock_count_approve()` / `admin_stock_count_delete()`: create
  and manage physical counts; only a complete draft can be approved to
  reconcile stock.
- `admin_purchases()` / `admin_purchase_order_new()` /
  `admin_purchase_order_detail()` / `admin_purchase_order_receive()` /
  `admin_purchase_order_cancel()`: create supplier orders, record partial
  receipts, and cancel only unreceived orders.
- `admin_buy_list()` / `admin_purchase_request_*()` / `admin_buy_flow()`:
  plan uncovered demand by supplier, manage direct/demand requests, link
  requests to purchase orders, and follow existing receipt/check progress.
- `admin_settlements()` and `admin_supplier_settlement_*()`: prepare
  settlements for finance-checked purchases, record supplier returns and
  signed adjustments, snapshot/send figures, confirm, print, and mark paid.
- `sw()`: serves `static/sw.js` at `/sw.js` with service-worker scope
  allowed at `/`.
- `login()` / `logout()`: verify configured username/password hash,
  establish the admin session with the configured actor name, or clear it.
- `admin()`: dashboard stats, today's order aggregate, recent orders,
  imported workbook timestamp/name.
- `admin_upload_images()`: processes a ZIP of GTM-named images; skips
  non-images, checks ID/file size, converts to WebP, updates image flag,
  and renders per-file results.
- `admin_clear_thumbnail_cache()`: removes generated `.webp` thumbnails
  and redirects to the dashboard.
- `admin_products()` / `admin_images()`: render product management list
  or image library; image page resolves actual file presence.
- `admin_product_add()`: renders generated-ID preview and reusable OOS
  IDs; on POST validates fields and either reserves a new ID or reuses
  an OOS ID, optionally saves image, logs activity, and redirects.
- `admin_product_edit()`: validates and saves product fields, handles
  optional image replacement/deletion, and provides current-generation
  price history.
- `admin_product_images()`: focused upload/replace/delete surface for a
  product image.
- `admin_product_delete()`: deletes a product only if it has no inventory
  ledger history; it does not itself call the image-file deletion helper.
- `admin_reps()` / `admin_rep_add()` / `admin_rep_edit()` /
  `admin_rep_delete()`: manage rep list and active status.
- `admin_orders()`: loads order rows, aggregates, rep breakdown, date
  list, and selected-day filter.
- `admin_order_detail()`: renders one order and its item snapshots.
- `admin_order_status()` / `admin_order_delete()`: update status or
  remove order and item rows.
- `export_prices_excel()`: admin-only workbook export of current
  products, excluding internal DB PK.
- `export_price_history_excel()`: admin-only export of current-generation
  price history.
- `admin_catalog_audit()`: shows duplicate IDs in DB, audits uploaded
  workbook for duplicates/blanks, previews cleaned rows, or exports a
  cleaned workbook.
- `upload_page()` / `upload()`: admin-only Excel import form and
  processing; upload accepts the standard Product Catalog or supported
  bilingual Stock worksheet, checks headers/numbers/blank/duplicate IDs,
  reconciles included stock quantities to Main warehouse with ledger entries,
  replaces the saved import file, imports via upsert, and pushes actual
  activity changes.
- `cleannum(value)`: removes trailing `.0` from whole-number form
  values.
- `sqlitedatetime(value)`: formats SQLite timestamp strings for display.
- `datetimeformat(value)`: formats Unix timestamps (used for workbook
  modification time).
- `timeago(value)`: renders SQLite timestamp strings as relative time.

### `db.py`

All of these functions use SQLite connections from `get_db_connection()`;
the module owns schema access and transactions.

#### Connection, schema, and record mapping

- `get_db_connection()`: opens configured SQLite DB and uses
  `sqlite3.Row`.
- `init_db()`: creates/migrates tables and indexes, repairs the ID
  counter, and bootstraps an empty database from the configured Excel
  file without flooding initial activity.
- `_row_to_dict(row)`: maps database columns into the public/template
  product dictionary shape, including Supplier, description, image flag,
  and latest-price metadata.
- `_log_activity(...)`: inserts one activity row inside the caller's
  transaction.
- `_format_price_change_details(...)`: formats changed retail/wholesale
  values for activity messages.
- `_format_activity_message(...)`: returns title/message pairs by event
  type and source.
- `_log_price_change(...)`: if retail or wholesale changed, inserts
  history and a matching activity event.
- `_log_status_change(...)`: logs only real status transitions as
  out-of-stock/back-in-stock events.

#### Push-subscription persistence

- `add_push_subscription(...)`: inserts or refreshes endpoint keys.
- `remove_push_subscription(endpoint)`: deletes a subscription.
- `get_all_push_subscriptions()`: returns stored subscriptions for
  delivery.

#### Product reads and activity/history

- `product_count()`: total product-row count.
- `get_all_products()`: returns products in PK order with latest price
  change/direction fields.
- `get_categories()`: sorted distinct non-empty categories.
- `get_product(product_pk)`: one product by internal PK with price
  metadata.
- `get_product_by_business_id(slug)`: one product by space-insensitive,
  case-insensitive business ID.
- `get_price_history(product_id, limit=100)`: history for a business ID
  and its current generation.
- `get_recent_price_changes(limit=50)`: latest current-generation
  history across products.
- `get_recent_activity(limit=30, before_id=None)`: current-generation
  activity feed, newest first, optionally using an ID cursor.
- `get_latest_activity_id()`: highest raw activity ID for unread checks
  and write-before/write-after push detection.
- `get_activity_after(after_id, limit=500)`: current-generation events
  written after a snapshot, oldest first.
- `get_stats()`: product/category/in-stock/OOS counts for admin.

#### Catalog audit and Product ID lifecycle

- `detect_duplicate_product_ids(rows)`: identifies duplicate IDs after
  stripping spaces and uppercasing.
- `build_cleaned_catalog_frame(df)`: removes blank IDs and keeps the
  first row per normalized ID.
- `get_duplicate_product_ids_in_db()`: duplicate scan of current DB
  products.
- `_highest_historical_gtm_number(conn)`: scans products, history, and
  activity for the highest GTM numeric ID.
- `_seed_id_counter_if_missing(conn)`: initializes/repairs the next ID
  against historical usage.
- `peek_next_product_id()`: read-only next-ID preview.
- `get_next_product_id(conn=None)`: reserves and returns a new ID,
  optionally in a caller-owned transaction.
- `get_available_product_ids()`: lists OOS rows whose IDs are eligible
  for explicit reuse.
- `reuse_product_id(product_id, data)`: verifies an existing OOS row,
  deletes its old image, increments generation, replaces product fields,
  logs replacement, and returns the stable internal PK; refuses reuse
  while the product has stock or an open purchase order.

#### Sales reps and orders

- `get_all_reps()` / `get_active_reps()`: return all reps or only those
  eligible for new orders.
- `get_rep(rep_id)`: lookup one rep.
- `rep_label(rep)`: formats exact saved/display label, normally
  `CODE (Name)`.
- `add_rep(...)` / `update_rep(...)` / `delete_rep(...)`: CRUD for reps.
- `create_mobile_catalog_snapshot()`: canonicalizes the full catalog,
  hashes/persists its immutable product JSON snapshot, and returns public
  product data without Supplier or generation plus the outlet/alias
  directory for authenticated offline selection.
- `get_mobile_rep_by_username(username)` /
  `get_mobile_rep_by_token_hash(token_hash)`: resolve mobile credentials
  or active token identity.
- `set_mobile_token_hash(rep_id, token_hash)`: persist one active token
  hash for the rep.
- `_normalise_outlet_text()` / `_resolve_outlet_id()`: normalize outlet
  spellings, resolve one unique name/alias, create an outlet for a new
  name, and leave ambiguous names unlinked rather than guessing.
- `get_all_outlets()` / `get_outlet()` / `get_public_outlets()`: load
  outlet summaries, profiles, order/visit history, or public-safe
  outlet data for authenticated snapshots.
- `create_outlet()` / `update_outlet()` / `add_outlet_alias()` /
  `delete_outlet_alias()`: validate and persist outlet profile changes.
- `create_mobile_order(...)`: transactionally resolves products against
  a saved catalog snapshot, aggregates quantities, saves snapshot prices,
  compares product generation/price/status to current catalog, stores
  review metadata, resolves the outlet, records an order-derived visit
  and optional GPS fix, and returns the existing order on a repeated
  rep/UUID.
- `create_order(rep_name, cart_items, outlet_name="", idempotency_key=None)`:
  returns an existing order for a repeated key, otherwise validates each
  PK/quantity, loads current prices, inserts order and line snapshots,
  and returns `(order_id, total_retail, total_wholesale)` or a null tuple
  if there are no valid lines.
- `get_all_orders(date_filter=None)`: newest-first order list with item
  count, optionally limited to a date.
- `get_order_summary(date_filter=None)`: order, outlet, rep, retail, and
  wholesale totals for an optional date.
- `get_orders_by_rep(date_filter=None)`: per-rep count/outlet/retail
  aggregation.
- `get_sales_report(start_date, end_date, rep_name=None)`: returns
  date-bounded overall/per-rep order counts and submitted/fulfilled
  retail totals, daily activity, and product quantities excluding
  cancelled orders.
- `get_order_rep_names()`: distinct saved rep labels for historical
  report filtering.
- `get_order_dates()`: distinct order dates newest first.
- `get_order(order_id)`: returns order header and ordered line items.
- `update_order_status(...)`: changes header status.
- `delete_order(order_id)`: explicitly deletes line items then header.

#### Product writes and Excel import

- `add_product(data)`: inserts product generation 1, immediately captures
  the product row ID before activity insertion, logs product-added event,
  and returns internal PK.
- `update_product(product_pk, data)`: updates product values and logs
  price/status changes in the same transaction.
- `delete_product(product_pk)`: refuses deletion if stock movement history
  or an open/partial purchase order references the product; otherwise
  removes the row and its zero balance.
- `validate_pricing_rows(path)`: validates supplier/base-price/B2C and
  retail/wholesale relationship rules for in-stock rows; OOS rows are
  exempt. Present helper, not wired into current `/upload` handler.
- `backup_before_import()`: snapshots the SQLite DB with SQLite's backup
  API to a timestamped file under `backups/`.
- `import_excel_into_db(path, replace=True, source=..., log_activity=True)`:
  normalizes import columns, upserts by Product ID, preserves optional
  description/Supplier when the workbook omits those columns, records
  price/status/add events, auto-assigns IDs for blank rows if called
  directly, warns on historical-ID reuse, and optionally marks missing
  products OOS. Returns row count and reuse warnings.

#### Inventory and physical counts

- `_validated_stock_number(...)`: rejects booleans, invalid/non-finite
  numbers, and quantities outside the allowed non-negative/positive range.
- `_stock_balance(conn, product_pk)`: returns the current persisted
  balance, defaulting to zero.
- `_record_stock_movement(...)`: appends a product-identity snapshot to
  the ledger and updates its balance in the same caller-owned
  transaction.
- `record_stock_movement(...)`: serializes receipt/issue writes with
  `BEGIN IMMEDIATE`, rejects negative resulting balances, and returns
  the movement ID.
- `get_inventory_products()` / `get_stock_movements(...)`: read current
  balances and newest-first movement history.
- `create_stock_count(...)`: snapshots every current product and its
  book balance into a draft count.
- `get_stock_counts()` / `get_stock_count(...)`: return count progress,
  detail rows, and current book quantities.
- `save_stock_count(...)`: validates and saves the full count-line
  mapping while the count remains a draft.
- `approve_stock_count(...)`: requires every line, checks product
  generations, writes only the net differences as movements, and seals
  the count atomically.
- `delete_stock_count(...)`: removes draft counts only.
- `create_purchase_order(...)`: validates supplier/order details and
  product lines, snapshots current product identities/costs, and stores an
  open order without changing stock.
- `get_purchase_orders()` / `get_purchase_order(...)`: return order
  summaries, line totals, and ordered/received quantities.
- `receive_purchase_order(...)`: validates partial/full receipt amounts,
  rejects over-receipts or product-generation changes, and writes purchase
  receipts plus line/status changes atomically.
- `cancel_purchase_order(...)`: cancels only open/partial orders with no
  received quantities.
- `get_demand_buy_list(...)` / `create_purchase_request(...)`: calculate
  demand after stock/request coverage and transactionally validate supplier
  request quantities.
- `get_purchase_requests(...)` / `get_purchase_request(...)` /
  `update_purchase_request(...)`: expose request progress and enforce edit,
  merge, close, and cancellation constraints.
- `create_purchase_order_from_request(...)` /
  `link_purchase_order_to_request(...)`: connect request lines to existing
  purchase-order creation/receiving without accepting client costs.

#### Delivery assignment and cash handovers

- `get_delivery_board()`: returns open orders, configured mobile reps, and
  handovers for the admin delivery workspace.
- `assign_delivery_order(...)`: verifies the order and active mobile rep,
  records assignment history, and atomically updates the order's assignee.
- `get_mobile_deliveries(...)`: returns only a rep's active assignments,
  with remaining quantities, cash collectible against delivered goods, and
  unhanded cash collections.
- `record_mobile_delivery_attempt(...)`: validates assignment, idempotency,
  remaining quantities, product generations, cash limits, and stock. Each
  attempt's stock movements and order status update commit atomically.
- `create_mobile_order(...)` / `create_mobile_visit(...)`: skip visit logging
  and outlet-pin learning within 20 m of a configured office pin; outlet pins
  are learned only from GPS fixes with accuracy of 60 m or better.
- `create_mobile_delivery_handover(...)`: validates ownership and exact
  unhanded delivery attempts, then records an idempotent cash-handover
  batch.
- `get_delivery_handovers(...)` / `verify_delivery_handover(...)`: provide
  admin review, one-time verification, received cash, and discrepancy
  history.
- `get_delivery_gps_mismatches(...)`: compares delivery GPS against the
  order visit pin or learned outlet pin using the configured distance limit;
  review markers retain the staff actor and timestamp.
- `delete_rep(...)`: refuses to remove reps referenced by delivery
  assignments, attempts, or handovers; deactivate those accounts instead.

### `services.py`

- `product_photo_slug()` / `build_product_image_filename()`: shared ID
  normalization and canonical image filename.
- `validate_product_form(data)`: requires a name and requires supplier
  for In Stock product submissions.
- `is_allowed_image_file(file_obj)` / `validate_image_size(file_obj)`:
  image extension/MIME and maximum-byte checks.
- `compress_to_webp(file_obj, max_width=None, quality=None)`: resizes,
  normalizes color/transparency, and returns encoded WebP bytes.
- `prepare_uploaded_product_image(file_obj, product_id)`: combines
  validation and conversion, returning bytes and canonical filename.
- `save_product_image(file_obj, product_id, image_dir=None)`: writes
  prepared WebP to the chosen/default image directory.
- `delete_product_image_files(product_id, image_dir=None,
  thumbnails_dir=None)`: removes canonical image and generated
  thumbnail if present; does not alter DB.
- `save_image_upload(...)`: validates/prepares/saves through the shared
  upload helper and returns saved filename.
- `generate_thumbnail(...)`: creates a configured-width WebP thumbnail
  from the first supported matching source image.

`app.py` also retains local image helpers, notably
`find_product_image()` (runtime file discovery), `product_thumbnail()`
generation wrapper, and `compress_to_webp()` (used by ZIP import). Avoid
assuming every image helper is defined only in `services.py`.

### `push.py`

- `_send_one(subscription, payload_json)`: validates subscription shape,
  invokes `pywebpush`, logs delivery failures, and removes 404/410 or
  malformed endpoints.
- `send_to_all(title, body, url="/")`: sends one payload to every stored
  subscription; a failing endpoint does not stop the rest.
- `notify_new_activity(events)`: sends a specific product deep link for
  one activity event or one generic catalog summary for a batch.

## 6. HTTP route reference

Staff routes require an active session and the listed permission. The
legacy configured owner login has full access. `/api/mobile/*` routes use
their documented bearer-token authentication.

| Method | Path | Access | Behavior |
|---|---|---|---|
| GET | `/` | `catalog.view` | List catalog; anonymous users are redirected to `/login`. |
| GET | `/product/<product_id_slug>` | `catalog.view` | Detail page; normalized business ID; custom 404 on miss. |
| GET | `/gallery`, `/gallery/<category>` | `catalog.view` | Category collage and image grid; `?page=` pagination. |
| GET | `/thumbnails/<product_id>.webp` | `catalog.view` | Serve or generate gallery thumbnail. |
| GET | `/api/prices` | `catalog.view` | Product JSON feed for staff clients/Power Query; includes Supplier. |
| GET | `/api/product-images` | `catalog.view` | Existing image paths for precache client. |
| GET | `/api/price-history` | `catalog.view` | Allowlisted price history; optional `?product_id=`. |
| GET | `/api/activity` | `catalog.view` | Activity feed; `limit` capped at 100, optional `before_id` cursor; returns latest raw ID and `has_more`. |
| GET | `/api/activity/summary` | `catalog.view` | Activity grouped by event type; `limit` capped at 500, optional `before_id`. |
| GET | `/api/push/public-key` | `catalog.view` | Returns VAPID public key. |
| POST | `/api/push/subscribe`, `/api/push/unsubscribe` | `catalog.view` | Manage browser push subscriptions. |
| POST | `/order/submit` | `orders.manage` | Validates rep/outlet/cart then creates or returns idempotent order. |
| POST | `/api/mobile/login` | Public credentials | Rep username/password → bearer token and rep identity; a new login replaces the rep's previous token. |
| GET | `/api/mobile/catalog` | Mobile bearer | Creates/reuses and returns public-safe catalog and outlets/aliases with immutable product snapshot ID, plus the area directory and its separate `area_snapshot_id`. |
| GET/POST | `/admin/areas` | `areas.manage` | View and add names in the mobile area directory. |
| POST | `/admin/areas/<int:area_id>/delete` | `areas.manage` | Remove a managed area name without changing outlet records. |
| GET | `/api/mobile/way-plan` | Mobile bearer | Returns the authenticated rep's current Way/day areas/fuel, or a Sunday preview of next Monday. |
| GET | `/admin/leader-prices` | `leader_prices.view` | Show Base Price and Base-based selling margins without Actual Base or B2C values. |
| POST | `/admin/leader-prices/toggle` | `leader_prices.toggle` | Enable or disable leader-price access. |
| GET/POST | `/admin/printers` | `orders.manage` | Manage per-user/per-device printer profiles and paper sizes. |
| POST | `/api/mobile/sync` | Mobile bearer | Accepts 1–50 orders; each order gets an independent result. Prices use the referenced saved snapshot; selected outlet IDs are verified and ambiguous free-text matches are not guessed. |
| GET | `/api/mobile/orders` | Mobile bearer | Returns up to 100 recent orders owned by the authenticated rep, including order-time line and price snapshots but no internal cost data. |
| POST | `/api/mobile/visits/sync` | Mobile bearer | Sync standalone outlet visits in retry-safe batches, with optional validated GPS. |
| GET | `/api/mobile/deliveries` | Mobile bearer | Returns only the caller's assigned open deliveries (no supplier or cost fields) and cash collections not yet included in a handover. |
| POST | `/api/mobile/deliveries/sync` | Mobile bearer | Accepts up to 50 retry-safe delivery-quantity or failed-delivery outcomes. Each successful attempt posts only its delivered quantities atomically; the order stays open until complete, while failure cancels the remaining balance. |
| POST | `/api/mobile/handovers/sync` | Mobile bearer | Records rep-declared cash handovers linked to exact, unhanded delivery cash records. |
| GET/POST | `/api/mobile/attendance` | Mobile bearer | Returns today's check-in, holiday, and office hours; records one daily check-in and snapshots whether/how many minutes late. |
| GET | `/admin/attendance` | `attendance.view` | Review daily check-ins, current holiday, and notes. |
| GET/POST | `/admin/attendance/settings` | Owner only | View/save office start and end times used for future check-ins. |
| POST | `/admin/attendance/holidays`, `/admin/attendance/holidays/<id>/delete` | Owner only | Add/remove a date that blocks mobile attendance check-ins. |
| POST | `/admin/attendance/notes`, `/admin/attendance/notes/<id>/edit`, `/admin/attendance/notes/<id>/delete` | Owner only | Manage dated notes linked to a sales rep. |
| GET | `/sw.js` | Public | Serves worker with root scope header. |
| GET/POST | `/login` | Public | Configured owner or active staff username/password login. |
| GET/POST | `/setup` | Public, opt-in | Creates the first named owner only when `GTM_ENABLE_FIRST_RUN_SETUP=1` and no staff users exist. |
| GET | `/logout` | Session | Clears session and private PWA caches before sign-in. |
| GET | `/language/<code>` | Public | Saves `en`, `my`, or `zh` in a first-party cookie and safely returns to a local page. |
| GET | `/admin` | `dashboard.view` | Permission-filtered dashboard. |
| GET | `/admin/announcements/feed` | `admin.access` | List pinned/recent staff notices, record current staff reads, and clear the unread badge; owner users retain the management view. |
| GET/POST | `/admin/announcements` | `communications.manage` | Publish, pin, and delete team announcements. |
| GET/POST | `/admin/users...` | `user_management.manage` | Create/edit/disable staff accounts and reset passwords. |
| GET/POST | `/admin/roles...` | `role_management.manage` | Create roles and assign permissions. |
| GET | `/admin/products` | Admin | Product management table. |
| GET/POST | `/admin/products/add` | Admin | Add product or reuse OOS Product ID. |
| GET/POST | `/admin/products/<int:product_id>/edit` | Admin | Edit product and view price history. |
| GET/POST | `/admin/products/<int:product_id>/images` | Admin | Focused product image management. |
| POST | `/admin/products/<int:product_id>/delete` | Admin | Delete product DB row. |
| GET | `/admin/images` | Admin | Image library and filters. |
| GET/POST | `/admin/upload-images` | Admin | Bulk image ZIP upload. |
| POST | `/admin/clear-thumbnail-cache` | Admin | Delete generated thumbnails. |
| GET | `/admin/reps` | Admin | Sales rep manager. |
| GET/POST | `/admin/reps/add` | Admin | Add rep. |
| GET/POST | `/admin/reps/<int:rep_id>/edit` | Admin | Edit rep and active flag. |
| POST | `/admin/reps/<int:rep_id>/revoke-mobile-session` | Admin | Revoke the rep's active mobile bearer session. |
| POST | `/admin/reps/<int:rep_id>/delete` | Admin | Delete rep. |
| GET/POST | `/admin/ways` | `team.manage` | Manage route areas/fuel, team rotation, and cycle anchor. |
| POST | `/admin/ways/add`, `/admin/ways/<way>/delete` | `team.manage` | Add or remove a route Way. |
| GET | `/admin/way-history` | `team.manage` | Review daily snapshots of team, Way, and active reps. |
| GET | `/admin/orders` | Admin | Order list and optional `?date=YYYY-MM-DD` filter. |
| GET | `/admin/deliveries` | Admin | Assign open orders to mobile-enabled reps and review same-day cash handovers. |
| POST | `/admin/deliveries/<int:order_id>/assign` | Admin | Assign or reassign a new order to an active rep with mobile credentials and a stock source location. |
| POST | `/admin/deliveries/handovers/<int:handover_id>/verify` | Admin | Record actual cash received and verify a pending rep handover; discrepancy remains recorded. |
| GET | `/admin/deliveries/gps-review` | Deliveries permission | Compare successful delivery GPS with order-visit GPS, falling back to the outlet pin; subtract both accuracy estimates and list threshold-exceeding attempts. Accepts optional `rep_id`, `from`, and `to` filters. |
| GET | `/admin/notifications` | Authenticated staff | Show alerts only for permitted domains and recent order edits only to staff with order access. |
| POST | `/admin/deliveries/gps-settings` | Deliveries permission | Set GPS mismatch threshold from 20–10,000 meters (default 200). |
| POST | `/admin/deliveries/gps-review/<int:attempt_id>/review` | Deliveries permission | Mark a current threshold-exceeding discrepancy as reviewed. |
| GET/POST | `/admin/outlets` | Admin | Outlet directory and profile creation. |
| GET | `/admin/outlets/<int:outlet_id>` | Admin | Outlet profile, aliases, linked visits, and recent orders. |
| POST | `/admin/outlets/<int:outlet_id>/edit` | Admin | Update outlet name, area, type, note, and optional credit limit. |
| POST | `/admin/outlets/<int:outlet_id>/aliases` | Admin | Add an alternate outlet spelling. |
| POST | `/admin/outlets/<int:outlet_id>/aliases/<int:alias_id>/delete` | Admin | Remove an outlet alias. |
| POST | `/admin/outlets/merge` | Outlets permission | Merge an explicitly selected source into a primary outlet; moves orders/visits and rejects collisions with third-party aliases. |
| POST | `/admin/outlets/duplicates/dismiss`, `/admin/outlets/duplicates/restore` | Outlets permission | Hide a reviewed outlet pair as distinct or restore its duplicate suggestion. |
| POST | `/admin/outlets/<int:outlet_id>/location/reset` | Outlets permission | Clear the learned outlet pin while retaining historical visit GPS. |
| GET/POST | `/admin/outlets/location-settings` | Outlets permission | Configure duplicate-proximity radius (0 disables GPS matches) and the optional office reference pin, which can be filled from the browser's current location. |
| GET | `/admin/sales-report` | Sales-report permission | Sales totals and performance by rep/product plus field visit totals/by rep/type/day; accepts `from`, `to`, and `rep` query parameters. |
| GET | `/admin/inventory` | Inventory permission | Location-specific balances and ledger; accepts `location_id` and optional `product_id` filters, limited to locations assigned to the signed-in staff account. |
| POST | `/admin/inventory/movement` | Inventory permission | Record a positive receipt or issue at an assigned location; rejects invalid quantities and insufficient stock. |
| POST | `/admin/inventory/transfer` | Inventory permission | Atomically issue from one assigned location and receive into another assigned location. |
| POST | `/admin/inventory/locations` | Inventory permission | Create a classified location with optional parent and site details; a non-owner creator receives access to a new root, while a child inherits the accessible parent scope. |
| POST | `/admin/inventory/locations/<int:location_id>/edit`, `/delete` | Inventory permission | Edit location classification and site details with cycle/stock safety checks, or archive an unused location while preserving historical references. |
| GET | `/admin/stock-counts` | Stock-count permission | List only counts for locations assigned to the signed-in staff account. |
| POST | `/admin/stock-counts/create` | Stock-count permission | Snapshot current products/balances for an assigned location into a draft count. |
| GET | `/admin/stock-counts/<int:count_id>` | Stock-count permission | View/edit a draft count or review an approved count only within assigned location scope. |
| POST | `/admin/stock-counts/<int:count_id>/save` | Stock-count permission | Save non-negative physical quantities for an assigned-location draft. |
| POST | `/admin/stock-counts/<int:count_id>/approve` | Stock-count permission | Require every line, atomically reconcile balances, and seal the count within assigned scope. |
| POST | `/admin/stock-counts/<int:count_id>/delete` | Stock-count permission | Delete a draft count only within assigned scope. |
| GET | `/admin/expiry` | Inventory permission | Review expired/expiring received batches from assigned locations. |
| GET | `/admin/purchases` | Purchase permission | Supplier order list filtered to assigned destinations. |
| GET/POST | `/admin/purchases/new` | Purchase permission | Create a supplier order with one or more products and an assigned destination; stock is added there only when received. |
| GET | `/admin/purchases/<int:purchase_order_id>` | Purchase permission | Purchase-order detail and partial receiving form within assigned destination scope. |
| POST | `/admin/purchases/<int:purchase_order_id>/receive` | Admin | Post partial/full receipt into the purchase lines and stock ledger; optional expiry dates are recorded per receipt batch. |
| POST | `/admin/purchases/<int:purchase_order_id>/cancel` | Admin | Cancel only an open order with no received quantities. |
| GET | `/admin/buy-list` | Admin | Show open-order demand net of allocated stock and open supplier requests. |
| GET | `/admin/purchase-requests` | Admin | Browse demand and direct supplier requests. |
| GET/POST | `/admin/purchase-requests/new` | Admin | Create a direct or validated demand request. |
| GET/POST | `/admin/purchase-requests/<int:request_id>` and `/update`, `/add-line`, `/remove-line/<int:line_id>` | Admin | View and edit request details and lines. |
| POST | `/admin/purchase-requests/<int:request_id>/shipment` | Purchase permission | Record a dated direct-request shipment against ordered, not-yet-received quantities without changing stock. |
| POST | `/admin/purchase-requests/<int:request_id>/direct-adjustment`, `/direct-return` | Settlement permission | Record a reasoned adjustment or received-goods return against a linked PO before its settlement; returns immediately update stock. |
| POST | `/admin/purchase-requests/<int:request_id>/line/<int:line_id>/cancel` | Purchase permission | Cancel an unreceived, unshipped direct-request quantity (including linked PO quantity) with a reason and one-use token. |
| POST | `/admin/purchase-requests/<int:request_id>/merge`, `/cancel`, `/close` | Admin | Merge compatible requests or close/cancel under lifecycle rules. |
| POST | `/admin/purchase-requests/<int:request_id>/create-purchase-order`, `/link-purchase-order` | Admin | Create a server-priced PO from remaining request quantities or link a matching existing PO. |
| GET | `/admin/purchase-requests/<int:request_id>/receive/<int:purchase_order_id>` | Admin | Open the existing PO receipt workflow after validating its request link. |
| GET | `/admin/buy-flow` | Admin | Track requests through linked PO receipt and finance check. |
| POST | `/admin/purchases/<int:purchase_order_id>/settlement` | Admin | Prepare one supplier settlement after full receipt and finance check. |
| POST | `/admin/purchases/<int:purchase_order_id>/prepayment` | Settlement permission | Record a direct-request supplier advance before full receipt; transferred into settlement when available. |
| GET | `/admin/settlements` | Admin | Show eligible purchases and settlement history. |
| GET | `/admin/settlements/<int:settlement_id>` | Admin | View Actual Base calculation, invoice comparison, returns, and settlement status. |
| POST | `/admin/settlements/<int:settlement_id>/returns` | Admin | Record a supplier return and reduce stock. |
| POST | `/admin/settlements/<int:settlement_id>/returns/<int:return_id>/delete` | Admin | Remove a draft return and restore stock. |
| POST | `/admin/settlements/<int:settlement_id>/adjust` | Admin | Save a signed settlement adjustment while draft. |
| POST | `/admin/settlements/<int:settlement_id>/send`, `/confirm`, `/pay` | Admin | Enforce draft → sent → confirmed → paid transitions; record multiple payments until the confirmed balance is cleared, with optional currency details. Sent figures are locked. |
| GET | `/admin/settlements/<int:settlement_id>/print` | Admin | Print/save the supplier settlement as PDF. |
| GET | `/admin/money`, `/admin/cashbox`, `/admin/cashbox/<cash_date>` | Finance permission | Review money movements, monthly cashbox, and daily cash reconciliation. |
| GET | `/admin/daily-file?date=<YYYY-MM-DD>&download=1` | Finance, inventory, or purchasing permission | Download the daily workbook; finance sheets are permission-gated and non-finance data is filtered to assigned stock locations. |
| GET | `/admin/devices` | Owner only | Monitor active staff browser, rep mobile, and outlet-shop sessions, with rep delivery GPS-capture status but no coordinates or session tokens. |
| POST | `/admin/devices/staff/<int:session_id>/rename`, `/revoke` | Owner only | Rename or immediately invalidate a selected staff browser session. |
| POST | `/admin/devices/mobile/<int:rep_id>/rename` | Owner only | Rename the active single-device rep mobile session. |
| GET | `/admin/push-monitor` | Owner only | Review active push-device subscriptions and recent per-device send outcomes without endpoint URLs or subscription keys. |
| POST | `/admin/push-monitor/subscriptions/<int:subscription_id>/rename` | Owner only | Rename a monitored push subscription. |
| POST | `/admin/money/entry`, `/admin/money/opening` | Finance permission; owner for opening balances | Record categorized movements and update opening account balances. |
| POST | `/admin/cashbox/<cash_date>/opening`, `/entry`, `/count`, `/verify` | Finance permission | Set starting cash, record movements, count, and close with a different verifier. |
| GET/POST | `/admin/finance` | Finance permission | Review the selected date range and record a validated operating expense. |
| GET/POST | `/admin/expenses/<int:expense_id>/edit` | Finance permission | Edit an existing expense; updates are written to the finance audit log. |
| POST | `/admin/expenses/<int:expense_id>/delete` | Finance permission | Delete an expense after confirmation and retain an audit record of the deleted values. |
| GET/POST | `/admin/departments` | Staff-management permission | Create/list department labels; deleting a department unassigns staff without changing roles. |
| POST | `/admin/departments/<int:department_id>/delete` | Staff-management permission | Delete a department label and leave its staff unassigned. |
| GET | `/admin/insights` | Finance permission | Monthly margin/expense estimates and outstanding delivered-invoice review. |
| GET | `/admin/ask?q=<question>` | Finance permission | Guided read-only answers for today's sales, month-to-date margin/expenses, outstanding/oldest invoices, and all open at-risk orders. |
| GET | `/admin/at-risk` | Finance permission | Review open orders affected by rising Actual Base costs and products whose Actual Base changed after their latest Retail/Wholesale update. |
| POST | `/admin/at-risk/mark`, `/admin/at-risk/unmark` | Finance permission | Mark an order's cost-risk lines handled or reopen them for review. |
| POST | `/admin/at-risk/review/mark`, `/admin/at-risk/review/unmark` | Finance permission | Acknowledge a product price review until Actual Base changes again. |
| GET | `/admin/receivables` | Finance permission | Review all fulfilled invoices with balances, outlet totals, and invoice-age buckets. |
| POST | `/admin/receivables/<int:order_id>/payments` | Finance permission | Record a capped partial/full collection only against a fulfilled invoice using the order-payment ledger. |
| POST | `/admin/receivables/<int:order_id>/due-date` | Finance permission | Set or clear an open fulfilled invoice's payment due date. |
| POST | `/admin/receivables/<int:order_id>/promises` | Finance permission | Log a dated payment promise up to the current outstanding balance. |
| POST | `/admin/receivables/<int:order_id>/reminders` | Finance permission | Log a manual customer-contact attempt; no message is sent automatically. |
| GET | `/admin/tax` | Finance permission | Estimate tax by day from fulfilled sales using the configured rate. |
| POST | `/admin/tax/rate` | Finance permission | Set a 0–100% tax-estimate rate; it is not filing advice. |
| GET/POST | `/admin/market-prices` | Product-management permission | View and record product-linked market/supplier price observations. |
| POST | `/admin/market-prices/<int:note_id>/delete` | Product-management permission | Remove a market-price note. |
| GET | `/admin/audit` | Owner only | Filter the catalog, order-edit, stock and finance audit feed, including expense edits/deletions, and review handled status. |
| POST | `/admin/audit/<source>/<int:record_id>/handled` | Owner only | Mark an existing source record handled without altering it. |
| GET | `/admin/backups` | Owner only | Create/list/download verified snapshots and restore from server or upload with explicit confirmation and a pre-restore safety copy. |
| GET | `/admin/orders/<int:order_id>` | Admin | Order detail. |
| POST | `/admin/orders/<int:order_id>/status` | Admin | Change order status. |
| POST | `/admin/orders/<int:order_id>/delete` | Admin | Delete order and line items. |
| GET | `/admin/export/prices.xlsx` | Admin | Current catalog workbook download. |
| GET | `/admin/export/price-history.xlsx` | Admin | Price history workbook download. |
| GET/POST | `/admin/catalog-audit` | Admin | DB/Excel duplicate audit and cleaned workbook download. |
| GET/POST | `/upload` | Admin | Excel catalog upload/import. |

For the remaining rows, `Admin` means an active staff session with the
specific permission mapped to that endpoint in `app.py`; it is not a
single shared admin flag. Unmapped routes require the internal
`admin.access` permission, which is granted to the built-in Owner role
and configured owner login. The built-in Owner role retains full
permissions.

## 7. Mobile order API status

The server-side `/api/mobile/login`, `/api/mobile/catalog`,
`/api/mobile/sync`, `/api/mobile/visits/sync`,
`/api/mobile/deliveries`, `/api/mobile/deliveries/sync`, and
`/api/mobile/handovers/sync` endpoints and their database support remain
in `app.py`/`db.py`. They authenticate rep credentials, issue bearer
tokens, return immutable catalog snapshots, accept snapshot-priced
orders and retry-safe standalone visits, list only the caller's assigned
deliveries with undelivered quantities, and sync quantity-based delivery
attempts and cash handovers. A partial delivery keeps the order assigned;
the server rejects quantities beyond the remaining balance and posts
stock movements atomically. The catalog
PWA uses these endpoints for authenticated offline field operations.
Pending order, visit, delivery, handover data, cached assignments, and
the bearer token are AES-GCM encrypted in IndexedDB using a
non-extractable device key; the service worker bypasses cache for
`/api/mobile/*`. HTTPS/Web Crypto are required, and browser-side
encryption is not protection from a compromised device or same-origin
script. The Flutter/Android client and its APK build tooling remain
removed.

## 8. Browser behavior and offline strategy

### Local/session state

- Cart and its idempotency token use localStorage, so drafts survive
  reloads. The submitted JSON excludes browser price values.
- For reps signed in to Offline field sales, the catalog snapshot,
  bearer token, queued orders, and standalone visits are encrypted in
  IndexedDB. Orders are durably queued before the working cart is
  cleared. Sync is explicit, batches at most 50, keeps failed records
  queued with visible errors, and safely retries a lost response using
  the same client UUID.
- The signed-in PWA must refresh the catalog while connected before a
  field visit. Offline prices reflect that immutable snapshot; the server
  reports a price mismatch if the current catalog changed before sync.
- Known outlet names and aliases are cached in the encrypted catalog
  snapshot. A spelling matching multiple outlets requires an explicit
  selection; unknown names are created as outlets on successful sync.
- Reps may explicitly opt in to attaching device GPS to an offline order.
  Coordinates are validated by the server, retained in the encrypted
  queued order until sync, then stored on the linked visit. Without the
  checkbox, the browser does not request location. The first valid visit
  coordinate fills an outlet's location only if it was previously unset.
- Reps may also record an encrypted standalone visit without creating an
  order. Visit type, optional note, outlet matching, and optional GPS are
  preserved offline; ambiguous outlet names are rejected unless the rep
  selects a matching outlet, and sync is idempotent.
- Admins assign new orders to reps with active mobile credentials. A
  signed-in rep downloads only their own open assignments, with previously
  delivered quantities removed. Delivery quantities are sealed into the
  encrypted queue before sync; each successful attempt atomically issues
  only those quantities from stock. The order stays assigned until all
  quantities are delivered, at which point it becomes fulfilled. A failed
  delivery requires a reason and cancels any remaining quantity without
  changing stock. Partial delivery is supported, including repeated
  attempts and idempotent retries.
- Cash collections are attached to a delivered attempt and cannot exceed
  the unpaid value of delivered items or the total order value. Reps queue
  a cash handover linked to the exact
  unhanded collections; an admin records actual cash received. Any
  declared/received difference remains visible. This is delivery cash
  custody tracking, not general customer payments, bank, or cashbox.
- Reps with delivery assignments or history cannot be deleted; deactivate
  their account instead so historical delivery and handover records remain
  attributable.
- Catalog search/sort/category/status/scroll use sessionStorage.
- Gallery preference and push subscription are local/browser state.
- English, Myanmar, and Chinese can be selected from public or admin
  navigation. `/language/<code>` stores the browser preference in a
  first-party cookie for one year and returns only to a validated local
  path. Local translation covers common catalog/admin interface strings;
  unmatched strings remain English. User-entered product and outlet values
  marked `translate="no"` remain unchanged.
- Last-seen activity ID and last offline sync timestamp are stored
  client-side; there is no user-account-specific notification state.

### Service-worker cache buckets

- `gtm-catalog-v46`: versioned static assets.
  This bucket is refreshed/removed on cache-version changes.
- `gtm-private-data-v1`: private catalog root and API responses; cleared
  during logout.
- `gtm-product-pages-v2`: stable private product detail page cache.
- `gtm-product-images-v2`: stable private product image cache.
- `gtm-gallery-pages-v2`: stable private gallery page cache.

Catalog and gallery pages use a network-first strategy with cached
fallback only when offline. Private API responses use the same strategy;
product images are network-first with offline fallback. Logout clears all
private data buckets. Other navigations are network-only; authenticated
mobile API requests bypass Cache Storage. Other static requests are
cache-first.

`precache.js` and `sw.js` manually duplicate the stable product/gallery
cache names. Keep them identical. The `v2` names invalidate caches created
when the catalog was public. When changing CSS/JS or the static asset
list, bump `CACHE_NAME` in `sw.js`; also ensure every required script and
the public shop offline shell are listed in `PRECACHE_ASSETS`. The
status-panel force refresh deletes all caches except the persistent
product-page bucket, then reloads.

Offline support remains subject to browser storage eviction and platform
behavior. iOS Home Screen installation and real-device testing are
particularly important; older handoff notes discuss known iOS limitations.

### ERP feature migration status

The `concepts/` prototype is a larger Flask ERP and is still being
migrated incrementally; it is not the live application. Implemented in
the current app are an outlet-scoped shop portal with password and optional
WebAuthn passkey sign-in, owner-issued single-use passkey setup links,
one-device enforcement with owner-managed device naming/release/rebind,
tier-filtered catalog and order history, encrypted offline shop order
capture/sync with server-side repricing, authenticated encrypted offline
staff order and standalone visit capture, structured outlet profiles,
aliases and visit history with explicit optional GPS capture, date-filtered
sales reporting, an auditable stock ledger, manual stock receipts/issues,
approval-based physical stock counts, supplier purchase orders with partial
receiving, quantity-based partial-delivery stock issue with delivery
assignment and cash handover verification, team/department staff labels,
role/permission administration, money book/cashbox, managed backup/restore,
estimated margin, outstanding-invoice review, tax estimates, market-price
notes, and an English/Myanmar/Chinese interface language selector with local
translations for common UI labels. Stock locations already provide separate
branch/warehouse balances, transfers, counts, and receipt/delivery movements.
Locations can be organized as a parent/child tree, categorized as warehouses,
branches, or shop/warehouse combinations, and store site dimensions and notes.
Each staff account has one home location in addition to its assigned location
scope; the home location is the default inventory view. Staff access is scoped by
explicit assignments and inherited by descendants. Inventory changes,
customer-return records/checks, purchase-order actions, and supplier
settlements/returns are filtered or checked against the related stock
location. Location kinds are not separately modeled.
Expiry is tracked per received purchase batch, not remaining live stock;
margin and tax numbers are estimates, not accounting/tax compliance.

## 9. Configuration and operation

`config.py` derives data paths from the repository directory. Relevant
environment names include:

- `GTM_ENV` (`production` requires the deployment settings below)
- `GTM_SECRET_KEY`
- `GTM_ADMIN_USERNAME`
- `GTM_ADMIN_PASSWORD_HASH`
- `GTM_VAPID_PRIVATE_KEY`
- `GTM_VAPID_PUBLIC_KEY`
- `GTM_VAPID_CLAIM_EMAIL`

The config module also sets image upload limits, accepted file formats,
WebP dimensions/quality, gallery page size, required Excel headers, and
local SQLite/Excel paths. In development, legacy fallback credentials
remain for local compatibility. Set `GTM_ENV=production` in deployment:
the app then refuses to start unless all six credential/VAPID settings
above are supplied. Use deployment-managed values and HTTPS (required
for service workers and encrypted offline orders). Never include actual
credentials or private keys in prompts, handoff docs, screenshots, or
commits.

The documented development/test command is:

```sh
pytest
```

Dependencies are listed in `requirement.txt`. Production entrypoint is
the Flask `app` object in `app.py`; Gunicorn is included as a dependency.
PythonAnywhere deployment may serve `/static/` directly using its static
file mapping while `/sw.js` remains a Flask route.

## 10. Tests

`tests/test_mobile_sync.py` covers mobile login/auth, Supplier exclusion,
snapshot-price preservation, price-mismatch flags, idempotent retry, and
token revocation when a rep is disabled or changes credentials.

`tests/test_outlets.py` covers order/visit linkage, standalone visit
sync/idempotence, alias resolution, explicit same-name outlet selection,
no-guess behavior for ambiguous names, opt-in GPS persistence, invalid
GPS rejection, and authenticated outlet admin pages.
`tests/test_sales_report.py` covers status totals, cancelled-line
exclusion, date filters, and report rendering.

`tests/test_inventory.py` covers receipt/issue ledger safety, complete
stock-count approval and idempotence, admin access checks, product-history
deletion/reuse guards, and purchase-order partial receiving/cancellation.
`tests/test_settlements.py` covers settlement eligibility, actual-cost
snapshots, supplier-return stock movements, draft-only edits, status
transitions, payment details, and admin access.
`tests/test_delivery.py` covers assignment/auth boundaries, atomic stock
issue and retry behavior, quantity-based partial deliveries and completion,
failed delivery, overcollection rejection, cash-handover
idempotence/verification, and delivery-rep deletion guards.
`tests/test_language.py` covers language preference persistence, safe
return redirects, supported-language fallback, and public/admin selector
rendering.
`tests/test_config_security.py` covers required production configuration
and development-only fallback behavior.

`tests/test_image_upload_helpers.py` covers:

- malformed push-subscription pruning/delivery continuation;
- admin image and product quick-filter rendering;
- admin-session check;
- environment-driven config values;
- Product ID to canonical image name mapping;
- WebP image preparation and ignoring client filenames;
- Excel blank/duplicate ID rejection;
- duplicate detection and cleaned workbook data;
- thumbnail generation and ZIP image upload;
- product price-change metadata and time formatting;
- catalog price-change badge markup.

`conftest.py` makes top-level modules importable from tests. Tests that
use the app/database should be mindful that `app.py` calls `db.init_db()`
on import and the configured DB path is the repository-local database
unless test setup overrides it.

## 11. Source-of-truth caveats for a future assistant

These are observations about the checked-out code, not instructions to
silently change behavior:

- `md/PROJECT_HANDOFF.md` may contain older worker references; the current
  `static/sw.js` declares `gtm-catalog-v46` and has persistent gallery and
  product-image caches.
- The old `md/gtm_catalog_project_path.md` contains unresolved conflict
  markers. Do not use it as a canonical current-state description.
- Older notes mention `backup_db.py`; that file is absent from the
  current repository file inventory. `db.backup_before_import()` exists,
  and local backup snapshots exist, but verify actual scheduled-backup
  setup separately.
- `db.get_all_products()` and related lookup queries calculate the
  latest-price badge metadata by `product_id` without applying
  `generation`; the dedicated price-history/activity methods do apply
  generation filters. If changing generation behavior, check those badge
  subqueries too.
- `/api/prices` requires `catalog.view` and serializes Supplier even
  though Supplier is described in the form as internal and is not
  displayed in the catalog UI. Treat the field as part of the current
  authenticated API contract unless the owner asks to change it.
- `admin_product_delete()` removes the DB row but does not remove its
  image file. The database delete helper likewise does not manage files.
- Image files and database/workbook contents are ignored runtime data,
  not portable source assets. A clone alone does not contain the live
  catalog, uploaded workbook, or full product image library.
- `validate_pricing_rows()` is implemented but is not called by the
  current upload route. The upload route does validate sheet/header and
  normalized Product ID blank/duplicate conditions.
- The image utilities exist both in `services.py` and, for some
  request-specific behavior, in `app.py`. Inspect their call sites before
  consolidating; app-side ZIP handling and runtime file lookup have
  distinct responsibilities.
- The current worktree already has unrelated/uncommitted changes in the
  service worker, base template, UI reboot stylesheet, and handoff file.
  A future assistant should inspect `git status` before modifying or
  reverting anything.

## 12. Suggested feature tracing

- **Catalog card/filter behavior:** `templates/index.html` →
  `static/js/catalog-filters.js` / `catalog-state.js` →
  `app.home()` → `db.get_all_products()`.
- **Product details/images:** `app.product_detail()` →
  `db.get_product_by_business_id()` + `find_product_image()` →
  `product_detail.html`; upload paths are admin image routes →
  `services.py`.
- **Excel import:** `admin_upload.html` → `app.upload()` →
  `validate_excel()` → `db.import_excel_into_db()` →
  price/activity logging → `notify_activity_since()` → `push.py`.
- **Order creation:** `_order_modal.html` and product-card data →
  `order.js` localStorage payload → `/order/submit` →
  active-rep validation → `db.create_order()` → `orders` and
  `order_items`; admin views use `db.get_all_orders()`/`get_order()`.
- **Mobile field sales:** `/api/mobile/login` and `/api/mobile/catalog`
  issue authenticated credentials/snapshots; `/api/mobile/sync` writes
  snapshot-priced orders; `/api/mobile/visits/sync` writes standalone
  visits → mobile helpers in `app.py`/`db.py` → `catalog_snapshots`,
  `orders`, `order_items`, and `outlet_visits`. The PWA is the field
  client; no Android client is included.
- **Activity bell:** product writes in `db.py` →
  `activity_log` → `/api/activity` or `/api/activity/summary` →
  `status.js`; optional OS notification flows through `push.py` and
  service-worker `push`/`notificationclick` handlers.
- **Offline changes:** page/asset additions usually need coordinated
  template script includes, `precache.js` URL enumeration, service-worker
  request strategy/cache bucket, static asset list, and a cache version
  bump.
