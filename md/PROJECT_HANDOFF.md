# GTM Catalog and ERP Concepts — Complete Project Handoff

**Purpose:** Give a new developer or AI assistant a reliable map of the
live catalog, its current features and constraints, and the complete
feature set represented by the separate `concepts/` ERP application.

**State verified:** 2026-10-31. The live application is the Flask/SQLite
PWA described in Part I. `concepts/app/` is a separate, much broader ERP
reference application described in Part II. A feature appearing in Part
II is **not** automatically present in the live application.

> **Source-of-truth rule:** Read the checked-out code before changing
> behavior. This guide describes current intent and the inspected
> implementation, but it does not replace tests or the database schema.
> If this guide and the code disagree, report the discrepancy and update
> the guide after confirming intended behavior.

> **Current access-control update:** The live catalog now requires a staff
> login. Anonymous requests for `/` go to `/login`; catalog pages, price
> APIs, order submission, and product images require a matching staff
> permission. `/admin/users` and `/admin/roles` provide staff-account and
> role management. The configured owner credentials remain a full-access
> compatibility login. This supersedes older statements below that call
> the catalog/APIs public or describe a single-admin-only model.

## Contents

- [I. Live catalog and field-sales PWA](#i-live-catalog-and-field-sales-pwa)
- [1. Architecture and repository map](#1-architecture-and-repository-map)
- [2. Live feature inventory](#2-live-feature-inventory)
- [3. Live data model and invariants](#3-live-data-model-and-invariants)
- [4. Live route and API reference](#4-live-route-and-api-reference)
- [5. Offline, security, and operational behavior](#5-offline-security-and-operational-behavior)
- [6. Tests and verification](#6-tests-and-verification)
- [II. `concepts/` ERP reference application](#ii-concepts-erp-reference-application)
- [7. What the concepts app is](#7-what-the-concepts-app-is)
- [8. Complete concepts feature inventory](#8-complete-concepts-feature-inventory)
- [9. Concepts route map](#9-concepts-route-map)
- [10. Concepts schema and source map](#10-concepts-schema-and-source-map)
- [III. Migration and continuation guide](#iii-migration-and-continuation-guide)

---

# I. Live catalog and field-sales PWA

## 1. Architecture and repository map

The live application is a server-rendered Flask site with a progressive
web app (PWA) front end. SQLite is the operational source of truth.
Excel is an import/export format; it is not queried on every request.
The installed PWA works offline for signed-in catalog browsing and supports
encrypted, queued field operations for authenticated reps.

```text
Browser / installed PWA
  ├── Flask routes and JSON APIs                 app.py
  ├── Jinja pages and shared template partials  templates/
  ├── Browser behavior                          static/js/
  ├── Offline cache and navigation policy       static/sw.js
  ├── Persistent encrypted field queue         IndexedDB + Web Crypto
  └── Local UI state                            localStorage/sessionStorage
             │
             ├── Operational database           db.py -> gtm_catalog.db
             ├── Product images                  static/product-images/
             ├── Last uploaded workbook          uploads/
             └── Push delivery                   push.py -> Web Push
```

### Application files

| File or directory | Responsibility |
|---|---|
| `app.py` | Flask initialization, request validation, route handlers, authentication, Excel handling, image routes, service-worker route, and template filters. |
| `db.py` | SQLite schema creation/migrations, transaction boundaries, reads/writes, business rules, catalog snapshots, orders, outlets, visits, delivery, inventory, and purchases. |
| `services.py` | Reusable product form and image validation, image conversion/storage/deletion, and thumbnail generation. |
| `push.py` | Sends Web Push notifications, prunes malformed/expired subscriptions, and batches activity notifications. |
| `config.py` | Paths, upload/image limits, Excel headers, DB location, and environment-based admin/session/VAPID configuration. Never copy secret values into documentation or source control. |
| `generate_vapid_keys.py` | One-time VAPID key-pair utility. Rotating keys invalidates existing browser push subscriptions. |
| `static/js/order.js` | Public online order/cart behavior; localStorage draft and idempotent submission. |
| `static/js/offline-orders.js` | Rep authentication, encrypted IndexedDB vault, cached snapshots/outlets/assignments, queued orders/visits/deliveries/handovers, and explicit sync. |
| `static/js/language.js` | Local English-to-Myanmar/Chinese UI phrase translation and language selector behavior. |
| `static/js/catalog-state.js`, `catalog-filters.js` | Catalog filter/search/sort state and filtering. |
| `static/js/price-badges.js` | Catalog price-change markers. |
| `static/js/status.js` | Activity/updates panel, service-worker status, push preference, last-sync and refresh behavior. |
| `static/js/precache.js` | Progress-aware pre-caching of public product/gallery pages and images. |
| `static/js/gallery.js` | Gallery tile and full-screen product-image browsing behavior. |
| `static/js/admin.js` | Admin upload page interactions. |
| `static/css/` | Main styles, admin styles, and shared UI reboot layer. |
| `templates/` | Public catalog, product, gallery, shared order/tab partials, admin pages, and login. |
| `tests/` | Focused Flask/SQLite integration and helper tests. |
| `requirement.txt` | Python dependency manifest (the filename is singular). |
| `md/project-structure.md` | Detailed system/function map; use this alongside this handoff. |

`gtm_catalog.db`, `uploads/`, product images, and `backups/` are runtime
data, not portable source. A source checkout alone does not contain the
working catalog, complete image library, or current uploaded workbook.
The `concepts/app/data/` database files are likewise separate local
reference data, not the live catalog DB.

## 2. Live feature inventory

### 2.1 Staff-gated catalog and product information

- `/` presents the searchable product catalog with category, status, and
  sorting controls, product cards, retail/wholesale prices, stock-status
  presentation, price-change indicators, copy-price action, and quantity
  controls for the order cart.
- Search, sort, category, status, and scroll state are retained in
  session storage as appropriate.
- `/product/<product_id_slug>` presents one product's details, image or
  placeholder, description, prices/status, copy-price and order controls.
  The business Product ID is used in the public URL; matching ignores
  spaces and case.
- `/gallery` and `/gallery/<category>` provide image-first category and
  product browsing, category collages, paging, a full-screen/swipe viewer,
  and offline-capable public pages/images. Gallery is for browsing; orders
  are entered from catalog/detail surfaces.
- Product and thumbnail files are stored separately from SQLite. The
  canonical uploaded product image is normalized from the business
  Product ID and converted to WebP; browser-supplied filenames are not
  trusted as the canonical name.

### 2.2 Order capture, review, and sales reps

- Signed-in browser order entry collects the active rep selected from an
  admin-managed list, outlet text, products, and quantities.
- The browser cart persists locally, but submits only product PKs and
  quantities. The server validates the rep and calculates prices/totals
  from current SQLite data. Browser-supplied prices are not authoritative.
- An idempotency key lets the same request safely retry after a timeout
  or double tap without creating duplicate orders.
- Admins list orders, filter by date, view summary/per-rep totals and
  line-item snapshots, update permitted status values, and delete orders
  only when delivery history does not prohibit it.
- Order headers and lines preserve rep/outlet/product/price snapshots so
  later edits to catalog or rep records do not rewrite order history.
- Sales reps are managed in admin. A rep can be active for legacy online
  order selection and may separately have mobile username/password
  credentials for authenticated offline workflows.

### 2.3 Authenticated offline field sales

- Reps sign in with their mobile username/password through
  `/api/mobile/login`. The server issues a bearer token; only its
  SHA-256 hash is stored server-side. A new login replaces the rep's
  previous token. Deactivation, credential changes, or removal revoke
  the token.
- An authenticated rep refreshes a catalog snapshot while connected.
  Snapshot prices/product identities are immutable for offline order
  creation; a changed current catalog is flagged for review at sync.
- Reps can queue multiple orders offline, save them durably before
  clearing a working cart, and explicitly sync while connected. The
  server accepts bounded batches and reports per-order success/failure;
  failed items remain queued with visible errors. Retrying the same
  client UUID is idempotent. Orders whose cumulative family demand exceeds
  stock at the default location are marked for stock review in the admin
  order list/detail; offline shop orders receive the same review flag.
- Signed-in reps can refresh a private recent-order list from
  `/api/mobile/orders`. It is scoped by the server-validated rep ID,
  includes saved line/price snapshots, and excludes internal cost fields.
- Reps may record a standalone outlet visit without placing an order.
  Visit type, note, outlet matching, and optional GPS are retained for
  sync; retries are idempotent.
- Offline orders and visits are encrypted at rest in IndexedDB using
  AES-GCM and a non-extractable device key. The token and cached
  snapshot/records are inside that vault. Browser-side encryption does
  not protect against a compromised device or malicious same-origin
  script.

### 2.4 Outlets, visits, and optional GPS

- Admins create and edit structured outlet profiles (area, shop type,
  notes, optional credit limit), add/delete alternate spellings, and
  inspect linked orders and visit history.
- Offline catalogs include known outlets/aliases. A unique alias/name
  can resolve to its outlet; ambiguous matches require the rep to choose
  explicitly and are never silently guessed. Unknown names can create an
  outlet when a valid order/visit sync is processed.
- Orders are linked to outlet profiles where resolved. Order-derived and
  standalone visits are shown in outlet history.
- GPS capture is explicitly opt-in. The browser does not request
  location unless the rep chooses it. The server validates coordinates;
  the first valid visit coordinate can populate an outlet location only
  when no location was previously set.

### Sales-team attendance

- Authenticated reps can submit one mobile check-in per work date. The
  attendance API returns that date's office hours and any holiday; a
  configured holiday blocks new check-ins.
- Owners configure office start/end times, manage holiday dates, and add,
  edit, or delete dated attendance notes. Staff with attendance-view
  permission can review the daily roster.
- Lateness is calculated from the server's local check-in time against the
  configured office start and stored with the check-in. Later office-hour
  changes do not rewrite historical late status or minutes. End time is
  informational and does not prevent check-in.

### 2.5 Delivery and cash handover

- Admins assign/reassign new orders to active reps configured for mobile
  sign-in. The delivery board shows outstanding work and cash handovers.
- A rep refreshes only their own active assignments. Remaining quantities,
  prior delivery attempts, and unhanded collections are provided without
  supplier/cost fields.
- Offline delivery supports partial quantities, repeated attempts, and
  failed-delivery outcomes. A delivery attempt is sealed in the encrypted
  queue before sync and is retry-safe.
- A successful attempt validates the assigned rep, idempotency key,
  undelivered quantities, product generation, cash amount, and available
  stock. Delivered quantities and stock-ledger issues are committed
  atomically. The order remains open/assigned until all quantities are
  delivered, then is fulfilled.
- A failed delivery requires a reason, cancels remaining quantities, and
  does not issue stock.
- Cash collected is associated with a delivered attempt and is capped at
  the eligible delivered/order value. A rep handover links exact,
  unhanded collections. Admin verification records actual cash received;
  any discrepancy remains visible.
- This is delivery cash custody tracking, not a general customer
  receivables, bank, expense, or cashbox ledger.
- Reps with delivery history cannot be deleted; deactivate them instead
  so delivery/handover attribution remains intact.

### 2.6 Inventory, counts, and supplier purchases

- Inventory is independent of the catalog editorial In Stock/Out Of Stock
  field. It has a persisted balance and append-only stock movement ledger.
- Non-owner/non-finance staff are scoped to explicitly assigned stock
  locations and their child locations. Existing staff are migrated to Main
  for compatibility; new staff default to Main, and owners manage location
  assignments. Inventory, counts, purchasing, expiry review, and delivery
  assignment enforce that scope on both page reads and writes.
- Admins record positive receipts/issues with a reason/reference. Invalid
  quantities and issues that would make stock negative are rejected.
- Physical stock counts snapshot products/book balances. Draft counts can
  be edited/deleted; approval requires every count line, checks product
  generation, reconciles atomically, records net adjustments, and seals
  the count against re-approval/edit.
- Supplier purchase orders contain one or more products and support
  partial receiving. Stock changes only when a receipt is posted, in the
  same transaction as purchase-line/status changes. Over-receipt and
  product-generation mismatch are rejected. An order with received
  quantities cannot be cancelled.
- Demand buy planning now subtracts allocated stock and open supplier
  requests from outstanding new customer-order demand, with shared pack
  stock allocated once. Demand quantities are checked again within a write
  transaction; direct requests remain distinct from demand-driven requests.
- Supplier requests can be created, edited, merged when supplier/type match,
  closed, or cancelled under lifecycle checks. They can create a purchase
  order using server-side product costs or link a matching existing order;
  receipt continues through the purchase-order workflow and updates linked
  request progress atomically.
- A supplier settlement can be prepared only after a purchase order is
  fully received and finance-checked. Its payable uses received quantity
  × Actual Base, less supplier-return value, plus a signed adjustment;
  invoice value is shown for comparison. Sending locks a JSON snapshot,
  followed by supplier confirmation and payment recording.
- Supplier returns in a draft settlement reduce stock immediately and
  can be removed only while draft, which restores stock through a reverse
  ledger movement. Customer returns remain a separate workflow.

### 2.7 Sales reporting, product history, and admin

- `/admin/sales-report` filters by date and optional historical rep label;
  it summarizes orders/statuses/retail totals, daily activity, rep
  performance, and product quantities. Cancelled orders are excluded
  from product quantity totals.
- Product prices/status are edited by admin; changes create price history
  and activity events. Product ID reuse is a new product generation so
  price/activity history is scoped to the current product incarnation.
- Admin catalog operations include add/edit/delete, image-only editing,
  image library/search, ZIP image upload, generated thumbnail cleanup,
  catalog import/audit, current-price Excel export, and price-history
  export.
- Excel upload validates the expected sheet/headers and rejects blank or
  duplicate Product IDs after normalization. Import upserts by Product
  ID; absent products can be marked Out Of Stock rather than deleted.
- The configured required workbook columns are Product ID, Product Name,
  UPC, Unit, Retail, Wholesale, Category, Status, Base Price, B2C, and
  Supplier. The low-level importer can preserve optional description or
  Supplier values when called directly with a workbook that omits those
  fields, but the current upload route validates the configured required
  headers first. Check both `validate_excel()` and
  `db.import_excel_into_db()` before changing the workbook contract.
- The catalog audit previews duplicate/blank IDs and can export cleaned
  workbook data. `validate_pricing_rows()` exists but is not called by
  the current upload route; do not assume its cost/price rules are
  enforced on import.
- Updates & Status shows product activity, a bounded/paginated activity
  feed, service-worker version, last offline sync, push subscription
  state, and a force-refresh action.
- Web Push can notify subscribed browsers of product/activity changes.
  Staff-gated API feeds include price history and activity. `/api/prices`
  includes the `Supplier` field even though it is not displayed in the
  catalog; treat this as the current authenticated API contract.

### 2.8 Language and UI

- English (`en`), Myanmar (`my`), and Chinese (`zh`) are selectable from
  public and admin layouts. English is the default.
- `/language/<code>` stores the choice in a first-party one-year cookie
  and validates the return path to prevent an external redirect.
- `static/js/language.js` translates exact local UI phrases and selected
  dynamic placeholder patterns. This is partial UI localization, not a
  complete translation of every label/message. Unmatched text remains
  English.
- User-entered product/outlet values marked as untranslated are not
  translated by the client script.
- `static/css/ui-reboot.css` provides the shared responsive visual system;
  admin uses its own navigation/workspace shell.

## 3. Live data model and invariants

SQLite tables are initialized/migrated by `db.init_db()`. The following
are the principal current data groups:

| Table(s) | Purpose and important data |
|---|---|
| `products`, `id_counter` | Catalog records, internal PK and business Product ID, name/UPC/unit/category, Retail/Wholesale/Base Price/B2C, status, optional Supplier/description/image metadata, generation, monotonic ID allocation. |
| `price_history`, `activity_log` | Append-oriented price/activity history, with product-generation scoping. |
| `sales_reps` | Active rep labels and optional mobile credentials/token hash. |
| `orders`, `order_items` | Order header/status and line-item snapshots; optional outlet, payment due date, idempotency, mobile snapshot/price review, offline stock-shortage review, assignment fields. |
| `order_payments` | Customer collections with paid date, method, reference, note and staff actor; the cashbook derives customer-payment lines from these records. |
| `order_payment_promises` | Promised payment date/amount, note and staff actor for collection follow-up. |
| `order_collection_reminders` | Manually logged customer contacts with date, channel, note and staff actor; no messages are sent automatically. |
| `catalog_snapshots` | Immutable server-side snapshots used to price offline orders. |
| `outlets`, `outlet_aliases`, `outlet_visits` | Outlet profiles, alternate names, order/visit linkage, optional coordinates and visit notes/types. |
| `outlet_merge_log` | Original source profile snapshots and actor/time history for explicitly confirmed outlet merges. |
| `outlet_duplicate_decisions` | Reversible, staff-attributed decisions marking a suggested outlet pair as distinct. |
| `business_settings` | Tax estimate rate, configurable outlet duplicate radius, office coordinates, and delivery GPS mismatch threshold. |
| `delivery_assignments`, `delivery_attempts`, `delivery_attempt_items` | Assignment history and retry-safe quantity outcomes. |
| `delivery_gps_reviews` | Staff actor/time for GPS discrepancies reviewed against the current threshold. |
| `delivery_handovers`, `delivery_handover_items` | Rep-declared collection batches and admin verification/discrepancies. |
| `stock_balances`, `stock_movements` | Current balances and movement ledger with product identity snapshots. |
| `stock_counts`, `stock_count_lines` | Draft/approved count headers and per-product physical/book quantities. |
| `purchase_orders`, `purchase_order_items` | Supplier orders, ordered/received quantities, and receipt progression. |
| `push_subscriptions` | Browser Web Push endpoint/key data. |

### Non-negotiable business rules

1. The internal product PK (`products.id`) is not the external/business
   Product ID (`product_id`). Public URLs and image names normalize the
   business ID; admin URLs generally use the internal PK.
   Generated IDs are monotonic; the add form previews the next ID without
   consuming it, and creation reserves it. Reusing an eligible
   Out Of Stock ID increments its generation.
2. Reusing an Out Of Stock Product ID for a different product increments
   its `generation`. Historical records are retained; current price and
   activity views must avoid mixing generations.
3. Online orders use current server prices. Offline orders use their
   signed-in rep's immutable server-side catalog snapshot. Order line
   prices/names are snapshots and must not be rewritten by later catalog
   changes.
4. The rep label on an order is a historical snapshot. Mobile auth is a
   separate bearer-token path, not a session cookie.
5. Inventory ledger writes and their balance changes are transactional.
   Never permit negative stock. Counts and purchase receiving also commit
   their related ledger/line/status updates atomically.
6. Stock is not deducted on order submission; it is deducted only by a
   successful delivery attempt. Failed deliveries do not change stock.
   The supported admin order status values are `New`, `Fulfilled`, and
   `Cancelled`; use delivery workflows for physical fulfilment.
7. Retried mobile order, visit, delivery, and handover operations must
   remain idempotent. Validate replay identity on the server.
8. Do not delete products/reps that have protected inventory/delivery
   history. Use supported status/deactivation workflows instead.
9. Service-worker caches must never persist authenticated mobile API
   requests/responses or serve cached admin/login navigations.
10. Use additive, migration-safe schema updates. `CREATE TABLE IF NOT
    EXISTS` alone does not migrate an existing table.

## 4. Live route and API reference

“Public” means no admin login is required. Mobile endpoints require the
rep bearer token. Admin endpoints require the configured admin session.

### Staff-gated catalog pages and APIs

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | `catalog.view`; anonymous users are redirected to `/login`. |
| GET | `/product/<product_id_slug>` | `catalog.view`; product detail page. |
| GET | `/gallery`, `/gallery/<category>` | `catalog.view`; gallery and category pages (`?page=` for paging). |
| GET | `/thumbnails/<product_id>.webp` | `catalog.view`; serve or generate product thumbnail. |
| GET | `/api/prices` | `catalog.view`; product JSON feed for staff clients/Power Query. |
| GET | `/api/product-images` | `catalog.view`; resolvable image paths for pre-cache. |
| GET | `/api/price-history` | `catalog.view`; allowlisted price history, optional `product_id`. |
| GET | `/api/activity`, `/api/activity/summary` | `catalog.view`; activity feed and event-type summaries with bounded pagination. |
| GET | `/api/push/public-key` | `catalog.view`; VAPID public key. |
| POST | `/api/push/subscribe`, `/api/push/unsubscribe` | `catalog.view`; manage browser push subscriptions. |
| POST | `/order/submit` | `orders.manage`; validate/submit online cart using server-authoritative prices and idempotency. |
| GET | `/sw.js` | Service worker with root scope. |
| GET/POST | `/login` | Configured owner or active staff account sign-in. |
| GET/POST | `/setup` | Optional first named owner setup; requires `GTM_ENABLE_FIRST_RUN_SETUP=1` and no existing staff accounts. Disable the flag after setup. |
| GET | `/logout` | Clear the session and private PWA caches before sign-in. |
| GET | `/admin/users` | `user_management.manage`; staff accounts. |
| GET | `/admin/roles` | `role_management.manage`; roles and permission assignments. |
| GET | `/language/<code>` | Save a supported language and safely return locally. |

### Mobile API

| Method | Path | Access / purpose |
|---|---|---|
| POST | `/api/mobile/login` | Rep username/password to bearer-token session. |
| GET | `/api/mobile/catalog` | Authenticated public-safe immutable catalog/outlet snapshot. |
| POST | `/api/mobile/sync` | Sync up to 50 snapshot-priced orders with per-order outcomes. |
| POST | `/api/mobile/visits/sync` | Sync standalone outlet visits with optional validated GPS. |
| GET | `/api/mobile/deliveries` | The authenticated rep's assignments/remaining lines and eligible unhanded cash. |
| POST | `/api/mobile/deliveries/sync` | Sync retry-safe delivery quantities or failed-delivery outcomes. |
| POST | `/api/mobile/handovers/sync` | Submit cash handover linked to exact delivery collections. |

All mobile routes require bearer authentication except login. The service
worker explicitly sends `/api/mobile/*` to the network without Cache
Storage. `/api/mobile/sync` and delivery/visit/handover sync return
per-item results; a batch can contain successful and failed records.

### Admin pages/actions

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/login` | Admin sign-in. |
| GET | `/logout` | Clear admin session. |
| GET | `/admin` | Dashboard. |
| GET | `/admin/products`, `/admin/images` | Product/image libraries. |
| GET/POST | `/admin/products/add` | Add product or reuse eligible Out Of Stock ID. |
| GET/POST | `/admin/products/<int:product_id>/edit` | Edit product and review history. |
| GET/POST | `/admin/products/<int:product_id>/images` | Focused image management. |
| POST | `/admin/products/<int:product_id>/delete` | Delete when history constraints allow. |
| GET/POST | `/admin/upload-images` | Upload image ZIP. |
| POST | `/admin/clear-thumbnail-cache` | Clear generated thumbnails. |
| GET | `/admin/reps` | Rep manager. |
| GET/POST | `/admin/reps/add`, `/admin/reps/<int:rep_id>/edit` | Create/edit reps and mobile credentials. |
| POST | `/admin/reps/<int:rep_id>/revoke-mobile-session` | Revoke a rep's current mobile bearer session. |
| POST | `/admin/reps/<int:rep_id>/delete` | Delete only if no protected delivery history. |
| GET | `/admin/orders` | Orders and optional date filter. |
| GET | `/admin/orders/<int:order_id>` | Order detail/history. |
| POST | `/admin/orders/<int:order_id>/status`, `/admin/orders/<int:order_id>/delete` | Status update or guarded deletion. |
| GET | `/admin/receivables` | Review open fulfilled invoices, due dates, aging and follow-up history. |
| POST | `/admin/receivables/<int:order_id>/payments`, `/due-date`, `/promises`, `/reminders` | Finance-only collection, due-date and manual follow-up actions. |
| GET | `/admin/deliveries` | Assignment board and cash handover review. |
| POST | `/admin/deliveries/<int:order_id>/assign` | Assign/reassign an order. |
| POST | `/admin/deliveries/handovers/<int:handover_id>/verify` | Verify handover and actual received cash. |
| GET | `/admin/deliveries/gps-review` | List successful-delivery GPS mismatches against the configured threshold; supports `rep_id`, `from`, and `to` filters and subtracts both GPS accuracy estimates. |
| POST | `/admin/deliveries/gps-settings` | Set the mismatch threshold from 20–10,000 meters (default 200). |
| POST | `/admin/deliveries/gps-review/<int:attempt_id>/review` | Record staff review of a current mismatch. |
| GET | `/admin/notifications` | Show permission-scoped actionable alerts and recent order edits to authenticated staff. |
| GET/POST | `/admin/outlets` | Outlet directory/profile creation. |
| GET | `/admin/outlets/<int:outlet_id>` | Outlet profile, aliases, orders, visits. |
| POST | `/admin/outlets/<int:outlet_id>/edit` | Edit profile. |
| POST | `/admin/outlets/<int:outlet_id>/aliases`, `/admin/outlets/<int:outlet_id>/aliases/<int:alias_id>/delete` | Add/delete aliases. |
| POST | `/admin/outlets/merge` | Merge an explicitly selected source into a primary outlet; moves orders, visits and aliases and records the source profile snapshot. |
| POST | `/admin/outlets/duplicates/dismiss`, `/admin/outlets/duplicates/restore` | Mark a suggested pair as separate or restore its duplicate warning. |
| POST | `/admin/outlets/<int:outlet_id>/location/reset` | Clear the learned outlet pin without deleting visit GPS history. |
| GET/POST | `/admin/outlets/location-settings` | Configure the outlet duplicate radius and optional office reference pin. |
| GET | `/admin/sales-report` | Date- and rep-filtered report. |
| GET/POST | `/admin/inventory`, `/admin/inventory/movement` | Balance/ledger and manual receipt/issue. |
| GET | `/admin/stock-counts` | Stock-count list. |
| POST | `/admin/stock-counts/create` | Start count snapshot. |
| GET | `/admin/stock-counts/<int:count_id>` | Count details. |
| POST | `/admin/stock-counts/<int:count_id>/save`, `/approve`, `/delete` | Save/approve/delete draft. |
| GET | `/admin/purchases` | Purchase order list. |
| GET/POST | `/admin/purchases/new` | Create supplier PO. |
| GET | `/admin/purchases/<int:purchase_order_id>` | Purchase details/receiving. |
| POST | `/admin/purchases/<int:purchase_order_id>/receive`, `/cancel` | Receive quantities or cancel eligible PO. |
| GET | `/admin/buy-list` | Show open-order demand net of allocated stock and open supplier requests. |
| GET/POST | `/admin/purchase-requests`, `/admin/purchase-requests/new` | Browse and create demand/direct supplier requests. |
| GET/POST | `/admin/purchase-requests/<int:request_id>` and request update/line/merge/close/cancel actions | Manage request lifecycle and connect lines to purchase orders. |
| GET | `/admin/purchase-requests/<int:request_id>/receive/<int:purchase_order_id>` | Open the existing PO receipt form after checking the request link. |
| GET | `/admin/buy-flow` | Follow linked request quantities through existing PO receiving and finance checks. |
| POST | `/admin/purchases/<int:purchase_order_id>/settlement` | Prepare a settlement for a fully received and checked purchase. |
| GET | `/admin/settlements` | Eligible purchases and settlement history. |
| GET | `/admin/settlements/<int:settlement_id>` | Settlement detail and figures. |
| POST | `/admin/settlements/<int:settlement_id>/returns`, `/adjust`, `/send`, `/confirm`, `/pay` | Edit draft, send, confirm, and record payment. |
| POST | `/admin/settlements/<int:settlement_id>/returns/<int:return_id>/delete` | Remove draft supplier return and restore stock. |
| GET | `/admin/settlements/<int:settlement_id>/print` | Print/save settlement PDF. |
| GET | `/admin/export/prices.xlsx`, `/admin/export/price-history.xlsx` | Admin workbook exports. |
| GET/POST | `/admin/catalog-audit` | Duplicate audit and cleaned workbook export. |
| GET/POST | `/upload` | Excel catalog import. |

## 5. Offline, security, and operational behavior

### Service-worker cache and PWA

Current service-worker cache identifiers:

- `gtm-catalog-v42`: versioned static assets.
- `gtm-private-data-v1`: private catalog root/API responses; cleared on logout.
- `gtm-product-pages-v2`: private product detail pages.
- `gtm-product-images-v2`: private product images.
- `gtm-gallery-pages-v2`: private gallery pages.

Product/gallery pages and images have separate persistent offline cache
buckets. Catalog pages/APIs are network-first with cached fallback when
offline; logout clears all private-data buckets. Admin/login navigations
are network-only. Authenticated `/api/mobile/*` requests bypass Cache
Storage.

When changing static JS/CSS or precached public pages, check
`PRECACHE_ASSETS`, update the worker's
cache version, and check `static/js/precache.js` cache-bucket names.
Offline storage may be evicted by the browser/OS; real-device Android and
iOS validation remains important.

### Authentication, deployment, and data protection

- Staff accounts use `staff_users` and `roles`/`role_permissions`. The
  configured owner login remains available as a full-access compatibility
  account. The sidebar is permission-filtered and route access is enforced
  server-side.
- Rep mobile authentication is separate. Password hashes and token hashes
  are stored server-side; the raw bearer token is held in the encrypted
  client vault.
- Production configuration uses `GTM_ENV=production` and deployment
  environment variables for session/admin/VAPID settings. Development
  fallback settings are not suitable for deployment. Never paste real
  keys/hashes into this handoff.
- HTTPS is required for service workers, Web Crypto, and secure PWA use.
- SQLite and uploads/images are persistent local data. Make and test
  external backups before production migration. Owner-only backup management
  now creates verified SQLite snapshots, supports server and uploaded-file
  restore, and makes a pre-restore safety copy. Keep a separate off-server
  copy and test recovery on a disposable database before use.
- Image upload limits/formats, WebP sizing, Excel required headers, and
  file paths are controlled in `config.py`.

### Important open/limited areas

- The live app now has staff team/department labels, order and finance
  audit records, customer payment records, and a money book/cashbox.
  Audit review now combines catalog changes, order edits, stock movements,
  and finance actions with owner-only handled markers. The notification center
  now shows permission-scoped cashbox, backup, delivery GPS, and owner audit
  alerts, plus recent order edits with per-staff unread counts. Remaining gaps include
  contractual invoice due dates/promises/reminders, guided advisor, and
  first-run/outlet portals. Insights, margin, tax estimates, and market-price
  notes are not an accounting/tax compliance system.
- No Android APK/client is part of this repository; the field client is
  the web PWA.
- Local translation is partial, as described above.
- Prior browser preview reported `ReferenceError: colorPriceChangeMarkers
  is not defined` from `static/js/price-badges.js`; it was not verified or
  resolved in the earlier UI session. Recheck in a browser before release.
- `admin_product_delete()` removes DB records but does not itself remove
  product image files; review both storage layers when changing deletion.
- A clone does not include live DB/workbook/image data.
- The dedicated price-history/activity readers scope records by product
  generation, but the latest-price badge metadata in
  `db.get_all_products()` and related lookup queries has historically
  used `product_id` without the generation condition. Recheck those
  subqueries if changing Product ID reuse or price-badge behavior.

## 6. Tests and verification

Current test suite files:

| Test file | Coverage |
|---|---|
| `tests/test_mobile_sync.py` | Rep login/auth, safe catalog fields, snapshot prices, price mismatch, idempotent retry, token revocation. |
| `tests/test_outlets.py` | Order/visit links and retry, aliases, ambiguity/GPS validation, proximity suggestions, dismiss/restore, pin reset, outlet admin pages, and safe merge history/collision checks. |
| `tests/test_sales_report.py` | Status/date/rep aggregation and cancelled-line handling. |
| `tests/test_inventory.py` | Ledger safety, stock-count approval, product deletion/reuse constraints, purchase receiving/cancellation. |
| `tests/test_settlements.py` | Settlement eligibility, snapshot math, supplier-return stock movement, state transitions, and admin access. |
| `tests/test_delivery.py` | Assignment/auth, stock issue atomicity/idempotency, partial/failed delivery, collection limits, handovers, GPS mismatch threshold/review and order-pin precedence, rep deletion. |
| `tests/test_language.py` | Cookie persistence, safe local redirect, language fallback, public/admin selector. |
| `tests/test_config_security.py` | Production required settings and development fallback behavior. |
| `tests/test_image_upload_helpers.py` | Push failures, admin/image pages, config, image conversion, Excel validation/audit, thumbnails, ZIP upload, price metadata. |

Verification last run during the language-switching work:

```text
python -m pytest -q                         54 passed
python -m py_compile app.py db.py config.py  passed
node --check static/js/language.js          passed
node --check static/js/offline-orders.js    passed
node --check static/js/order.js             passed
node --check static/sw.js                   passed
git diff --check                            passed
```

Run the focused tests relevant to any code changes, then the full suite
with `python -m pytest -q`. Test against a temporary/test database; do
not use the live `gtm_catalog.db` casually.

---

# II. `concepts/` ERP reference application

## 7. What the concepts app is

`concepts/app/` is a separate Flask + SQLite ERP prototype/reference,
not the live catalog app. It has its own `app.py`, templates, CSS,
service worker, import utility, and local DB files. It contains many more
business workflows than the live catalog. It is the source for future
feature migration and UX ideas; its data files and DB must not be merged
into the live catalog without explicit schema/data migration.

The concepts prototype represents a single-business distribution ERP:
catalog/pricing, purchasing and finance review, inventory, orders,
delivery, outlets/visits, payments, cashbox, reports, staff/roles,
notifications/audit, backup/restore, tax, and guided business questions.
The concepts features below describe what is represented by its routes,
templates, and code. They are **not a certification of production
readiness**; workflows should be tested and reviewed before migration.

### Concept source layout

| Path | Responsibility |
|---|---|
| `concepts/app/app.py` | ERP routes, session/user/permission logic, database helpers, domain rules, calculations, PWA APIs, backup/restore, and advisor logic. |
| `concepts/app/templates/` | Page and form surfaces enumerated in §10. |
| `concepts/app/static/style.css` | Concept app's separate visual system. |
| `concepts/app/templates/sw.js` | Concept app's service worker template. |
| `concepts/app/import_master.py` | Utility to seed/import the concept app's initial master data. |
| `concepts/app/data/gtm.db` | Concept app's own SQLite data file. |
| `concepts/app/data/backups/` | Concept app backup data. |
| `concepts/app/README.md` | Initial Phase 1 overview; not the complete or necessarily latest feature inventory. |

### User, role, and visibility model

- First-run setup creates an Owner account; login uses named user
  accounts, not the live app's single configured admin.
- The reference includes Owner, Warehouse, Sales, and Finance role
  concepts, plus editable roles/permissions.
- Users can be active/disabled, assigned to teams and departments, and
  marked as team leaders. User management includes account creation,
  edits, role/department/team assignment, password changes, and
  activation toggles.
- Permission checks gate feature areas and specific actions. Actual Base
  cost is intended to be visible only to Owner and Finance; Sales Team
  Leader has a separate leader-price view/feature toggle.
- Areas are separately managed for outlet and delivery geography.
- Business name/address/phone settings feed printable business
  documents. Language preference is English/Myanmar/Chinese using the
  concept app's translation helper.

## 8. Complete concepts feature inventory

### 8.1 Dashboard and operations overview

- Main dashboard groups business health into sales/orders, money, audit,
  analysis, management, and delivery areas.
- Quick links/summary cards expose today's work, orders, deliveries,
  cash/payment status, checks/approvals, outstanding requests, visits,
  and alerts.
- Separate sales dashboard gives sales users their own order-oriented
  view; delivery dashboard gives delivery users their assigned work.
- The concept app has a PWA manifest/service worker and a catalog route.

### 8.2 Products, pricing, supplier state, and pack relationships

- Product master records include SKU/name/category/unit/UPC, supplier,
  image, sellable state, on-hand stock, and multiple price/cost concepts:
  Base Price, Actual Base, Retail, Wholesale, and B2C.
- Margin/risk indicators use cost and selling prices; configurable
  `risk_pct` and price-review controls help identify risky/changed prices.
- Product list supports search and category/supplier/sellable filters,
  supplier enable/disable, product add/edit, stock adjustment, and
  sellable on/off state.
- Product pack links associate small/large pack products with a
  conversion factor and direction. The interface supports link/unlink,
  confirm/dismiss, and handles possible duplicate/ambiguous matches.
- Leader-price view exposes selected base/margin information to
  authorized sales-team leaders when enabled.
- Market prices are stored separately for advisory comparison (see
  §8.15).
- Product/price snapshots support historical orders and purchasing.

### 8.3 Stock ledger, stock count, expiry, and product returns

- Stock is managed per named warehouse/branch with an append-only movement
  history. Existing global balances migrate into Main warehouse; admins can
  add locations, adjust quantities, and transfer stock atomically between
  locations. Purchase receipts and delivery issues use their selected
  destination/source, and linked returns follow the originating location.
- Physical stock counts are scoped to one location, with count-line entry,
  draft save/delete, and approval/reconciliation workflow. Approval creates
  adjustments instead of silently overwriting historical moves.
- Expiry page surfaces near/expired batch stock by location. Issues and
  count reductions consume dated batches earliest-expiry-first; transfers
  preserve their batch allocations. Untagged receipts, positive count
  adjustments, and good customer returns are not assigned expiry dates.
- Returns/damage page records returned product quantity, return kind
  (good/damaged), reason, associated order/outlet/supplier or settlement,
  and value. Finance/authorized checking is represented as a separate
  action; good returns and damaged goods have distinct stock handling.
- Supplier return lines can be added to/deleted from a draft settlement;
  a supplier return reduces stock when recorded.
- The concept app's stock and return flows are more integrated than the
  live app's purchase-only receiving and should not be migrated as a
  single unreviewed route.

### 8.4 Purchase entry, finance check, landed costs, and currency

- Purchases record supplier, supplier invoice number, purchase date,
  product lines, quantities, unit costs, expiry, notes, and optional
  additional/landed costs.
- Purchase workflow separates warehouse receipt from finance checking:
  a received purchase can remain pending check; authorized review can
  confirm costs and update product Base Price.
- Extra costs are captured with notes and allocated as part of purchase
  cost. A foreign-currency memo captures currency, amount, and exchange
  rate.
- Purchase details support check/approval and cancellation where allowed.
  Once checked, purchase fields are more restricted; the code documents
  Owner-only exceptions for certain corrections.
- Purchase records and ordered/received quantities feed the demand buy
  list and supplier settlement.

### 8.5 Demand planning, buy list, supplier requests, and receiving

- Demand-driven buy list combines stock on hand, sales/order demand,
  orders not yet delivered, supplier/product grouping, and purchase
  pipeline to identify what should be bought.
- Demand and direct-driven buying are separate groups. A “why” drilldown
  explains product need and traces demand to unfulfilled invoices so
  old/new demand is not blended without explanation.
- Users can filter/select products, set quantities, choose supplier, add
  notes, and create a supplier Order Request from selected buy-list rows.
- Direct/manual requests are supported alongside requests created from
  demand.
- If an open request exists for the same supplier and request kind, the
  user gets a merge-choice flow to add to that request or create a new
  one; a request token protects repeated form submissions.
- Requests have editable line items/quantities/notes, print view,
  cancellation, closure of unreceived remainder, and receiving workflow.
- Receiving a request can open/create a purchase record; partial receipt
  and explicit closing of remaining quantities are represented.

### 8.6 Sales orders, outlet choice, pricing, discounts, and invoice

- Sales users create orders from a product picker and select a retail or
  wholesale tier per line. The form supports outlet selection/creation,
  area/shop type/note, product search, quantities, price entry, and
  discounts (including invoice-level flat discount).
- Outlet selection can use proximity/location and explicitly resolve an
  ambiguous outlet instead of silently choosing a potentially wrong one.
- Submitted orders store historical product/price/quantity/discount
  information and are assigned a status. Authorized staff can edit
  orders/lines/discounts while rules permit.
- Orders support attach/resolve outlet, status transition, delete where
  permitted, and invoice page with print/PDF-friendly layout and
  business-profile letterhead.
- Customer payments are separate payment records against an order, with
  amount/date/method/note and add/delete actions. This permits partial
  payments rather than only marking an entire order paid. Finance users can
  set an invoice due date, record capped collections and dated payment
  promises, and log manual contact attempts from the receivables page. Aging
  uses the due date when present and falls back to the order date. Reminder
  entries are activity records only; the app does not send SMS or email.
  The money book derives customer-payment lines from payment records.
- Order create/edit changes are recorded and exposed to notifications/
  audit mechanisms; order form tokens help guard duplicate submissions.

### 8.7 Offline sales PWA and offline order edits

- Catalog/PWA provides product search/category, outlet selectors and
  order capture while online or offline.
- The device caches catalog/product information and the authenticated
  user's own recent orders (today/yesterday) for offline viewing.
- Orders created offline are queued and synced later. The order API is
  per-user; the server validates queued records when applying them.
- Existing synced orders can be edited offline and queued for later
  application. Each queued edit is independently checked and gets an
  individual result.
- Cached outlet lists include details such as note/location; visit-probe
  endpoint helps capture a location check from the phone.
- Concept delivery has its own offline page/queue and endpoints,
  described in §8.8.
- The reference relies on service-worker/cache and browser storage. Its
  precise encryption-at-rest and device-key guarantees must not be
  assumed to match the live app's AES-GCM vault.

### 8.8 Delivery dispatch, partial delivery, GPS checks, and handover

- Dispatch board filters by day/area and lists orders to deliver. Orders
  can be assigned individually or in bulk to a delivery user; board and
  dashboard show delivery progress.
- Delivery confirmation records per-line delivered quantity, collection
  amount/method/note, optional GPS coordinates/accuracy, and delivery
  note. Partial quantity is supported.
- A failed delivery requires reason/note and cancels the undelivered
  invoice balance according to the concept workflow.
- Delivery phone view downloads only the logged-in delivery user's
  outstanding orders. Offline delivery outcomes are queued and synced
  independently, with server-side validation at application time.
- GPS checks compare sale/outlet and delivery locations; a configurable
  distance threshold creates a warning. A review page lists flagged
  deliveries and an authorized user can mark that the discrepancy was
  reviewed.
- Cash collected on delivery is handed over by deliverer/date. An
  authorized verifier records the cash received and its verification.
- Delivery states/attempts, GPS flags, and handovers feed notifications,
  audit, sales and money views.

### 8.9 Outlet CRM, visits, aliases, pins, and duplicate handling

- Outlet directory supports search and filters by area/shop type; outlet
  details show profile, aliases, visit frequency, recent invoices,
  sales/order history, map link, and contact/credit information.
- Outlet profile includes name, area, notes, shop type, credit limit, and
  geographic pin. Alternate spellings are managed as aliases.
- Visits are linked to reps/outlets and surfaced as visit frequency and
  date-filtered visit reports.
- The admin directory suggests exact normalized name/alias matches and
  opted-in outlet pins within the configurable 0–5,000 m radius (default
  100 m; zero disables GPS suggestions). Staff can inspect the pair, mark it
  as distinct (and later restore the suggestion), merge duplicates, or reset
  a moved outlet's learned pin. Resetting the pin retains historical visit GPS.
- Admins can save an optional office reference pin, or fill it from the
  browser's current location. Visit GPS within 20 m of it is not logged as an
  outlet visit or used to learn an outlet pin; existing pins and visit history
  remain unchanged. The pin is not used for delivery checks.
- Outlet merge/reattribution affects linked outlet identity and history;
  it is a destructive domain operation and needs careful migration tests.

### 8.10 Sales reports, analysis, profit, and at-risk review

- Sales report filters by rep and date interval and presents order/sales
  performance.
- Analysis pages include ranked/aggregated views such as outlet/shop
  type vs purchase frequency, outlet visit frequency, product sales
  totals, monthly product activity/velocity, and products not selling.
- Profit page presents monthly business profitability from recorded
  sales/cost/expense data. Validate the calculation and included order
  statuses before using as an accounting statement.
- At-risk view surfaces actionable orders whose sale price is below
  relevant cost thresholds, grouped by severity. In the live app, `/admin/at-risk`
  flags New orders when current Actual Base exceeds the per-line cost snapshot,
  distinguishes below-cost orders from reduced-margin orders, and lets finance
  users mark lines handled until cost rises again. A separate product review
  list flags Actual Base changes made after the last Retail/Wholesale update;
  its handled mark expires when Actual Base changes again.
- Sales dashboard and daily-file export provide quick operational
  summaries/downloads.

### 8.11 Expenses, money movements, and cashbox

- Expenses are date/category/detail/amount/payment-method records with
  add/edit/delete and date/month summaries.
- Money ledger records cash inflows/outflows and transfers (for example
  capital, owner draw, or inter-group transfers), with direction,
  category/group, note, date, and amount. Owner controls opening balance.
- Money page includes daily records and a cash count/reconciliation
  surface; the code notes that the cash count was superseded by the
  dedicated Cashbox workflow.
- Cashbox is day-based: create/open day with starting cash, add/delete
  categorized in/out movements and destinations, count cash, capture
  discrepancies/reasons, and verify/close the day.
- Denomination count records currency-note counts and supports editing
  denomination details. Monthly/day summaries show cashbox status.
- Cashbox is intended to be auditable; it is not the same as the live
  app's delivery-only handover tracking.

### 8.12 Supplier settlement, supplier returns, and payment

- Settlement list groups purchase records for supplier reconciliation and
  shows whether a draft settlement exists.
- A settlement draft can include supplier returns/quantities/reasons,
  adjustments with notes, and cost totals.
- Workflow stages represent preparing, sending/confirming with supplier,
  and paying/recording payment date/method/reference.
- Print view produces a supplier settlement document.
- Supplier return stock effects and settlement states are represented
  separately from ordinary customer payments.

### 8.13 User notifications and audit

- Notification page/feed surfaces order edits, review-needed changes,
  and operational reminders. Notifications may be marked handled/
  acknowledged by authorized users.
- Audit page filters by date/person/type and lists pending audit notices.
  Authorized Owner marks a notice handled; who/when is recorded and the
  pending badge/feed entry clears.
- Audit events include order edits and other important actions; do not
  assume the live catalog's product activity feed is equivalent to this
  broader audit system.

### 8.14 Business settings, tax, and backup/restore

- Business settings store business name/address/phone used on invoices,
  settlement prints, and issue/request slips.
- Tax page stores/edits a rate and displays period-specific tax
  information. Confirm exact accounting/tax behavior and legal
  requirements before production use.
- Backup page can create a DB backup, list/download backups, restore a
  server backup, or upload a DB file for restore. Restore actions include
  confirmation/form-token handling and filename validation.
- Backup/restore is materially destructive: preserve an independent
  backup, validate the target file, and test recovery on a copy before
  invoking in any real deployment.

### 8.15 Guided “Ask” advisor and market price notes

- The live app now has a finance-permission-gated guided Ask page for
  today's submitted/fulfilled sales, month-to-date estimated margin and
  expenses, pending purchase/return/handover checks, outstanding/oldest
  invoices, open orders affected by rising costs, 30-day quiet outlets, and
  open-order stock demand, plus today's cash/digital/bank/other money flow.
  Each answer is read-only and links to the related report.
- Product questions compare current retail with the latest manually
  observed market sell price, show buy-price context against Actual Base,
  show non-cancelled supplier purchase-cost history, and calculate
  indicative margin/cost context without changing catalog prices. The
  market manager remains separately permission-gated.
- The concept app additionally provides selected-product comparisons,
  and outlet purchasing questions. Those remaining operational questions
  are not yet in the live app.
- Market price manager records town/area, product/kind, observed price,
  date, source, and note; rows can be reviewed/deleted.
- The `ask_answer` / product-answer helpers derive an answer from local
  ERP data and stored market-price notes. Treat this as in-app
  rule-based decision support, not as an external LLM, financial adviser,
  or authoritative forecast.

### 8.16 Language, printable documents, and navigation

- `base.html` contains the role-sensitive navigation and language
  selector; `_tabs.html` exposes grouped operational workflows.
- The language route supports a language preference used by the local
  translation helper. Concept templates use `t(...)` for many strings;
  coverage should be measured before claiming every text is translated.
- Invoice, supplier request, settlement, and other print templates are
  designed for browser print/PDF workflows.
- The concepts service worker/manifest provide installable-app behavior
  and offline support for the catalog and field workflows.

## 9. Concepts route map

This is the route-family index from `concepts/app/app.py`. It is a
reference map, not an access-control grant: most operational pages/actions
are permission-checked, and the route's actual guard is authoritative.

| Domain | Pages/actions |
|---|---|
| Setup/auth/language | `/setup`, `/login`, `/logout`, `/lang/<code>` |
| Dashboard | `/` |
| Outlets | `/outlets`, `/outlets/<int:olid>`, `/outlets/<int:olid>/edit`, `/outlets/<int:olid>/alias-add`, `/outlets/<int:olid>/alias-del`, `/outlets/dup-dismiss`, `/outlets/<int:olid>/pin-reset`, `/outlets/<int:olid>/merge` |
| Analytics/business | `/analysis`, `/profit`, `/sales-report`, `/visits`, `/at-risk` and its mark/unmark/review actions, `/daily-file` |
| Settings | `/settings/leader-prices`, `/leader-prices`, `/settings/office`, `/settings/gps-mismatch`, `/settings/business` |
| People/admin | `/users`, `/users/<int:uid>/edit`, `/users/<int:uid>/team`, `/users/<int:uid>/password`, `/users/<int:uid>/leader`, `/users/<int:uid>/toggle`, `/users/<int:uid>/role`, `/users/<int:uid>/department`, `/roles`, `/roles/<int:rid>/edit`, `/roles/<int:rid>/delete`, `/departments`, `/departments/<int:did>/rename`, `/departments/<int:did>/delete`, `/areas`, `/areas/<int:aid>/delete` |
| Product/catalog | `/products`, `/products/new`, `/products/<int:pid>/edit`, `/products/<int:pid>/sellable`, `/suppliers/toggle`, `/products/<int:pid>/adjust`, `/products/<int:pid>/pack-link`, `/products/<int:pid>/pack-unlink`, `/products/pack-confirm`, `/products/pack-dismiss`, `/catalog`, `/api/products`, `/manifest.webmanifest`, `/sw.js` |
| Purchases | `/purchases`, `/purchases/new`, `/purchases/<int:puid>`, `/purchases/<int:puid>/extra`, `/purchases/<int:puid>/fx`, `/purchases/<int:puid>/check`, `/purchases/<int:puid>/cancel` |
| Sales orders | `/orders`, `/orders/new`, `/api/products`, `/orders/create`, `/orders/pick`, `/orders/pick-cancel`, `/api/orders`, `/api/my-orders`, `/api/order-edits`, `/api/outlets`, `/api/visit-probe`, `/orders/<int:oid>`, `/orders/<int:oid>/attach-outlet`, `/orders/<int:oid>/status`, `/orders/<int:oid>/payment`, `/orders/<int:oid>/payment/<int:pid>/delete`, `/orders/<int:oid>/invoice`, `/orders/<int:oid>/edit` |
| Delivery | `/delivery-board`, `/delivery/assign`, `/orders/<int:oid>/assign`, `/deliver/<int:oid>`, `/api/my-deliveries`, `/api/delivery-attempts`, `/delivery-offline`, `/attempts/<int:aid>/gps-check`, `/gps-check`, `/handover`, `/handover/verify` |
| Returns/stock | `/returns`, `/returns/<int:rid>/check`, `/export/stock.xlsx`, `/stock`, `/stock-count`, `/stock-count/create`, `/stock-count/<int:cid>`, `/stock-count/<int:cid>/save`, `/stock-count/<int:cid>/approve`, `/stock-count/<int:cid>/delete`, `/expiry` |
| Buying and receiving | `/buy-group`, `/buy-list`, `/buy-list/why`, `/requests/merge-choice`, `/requests/from-buylist`, `/requests`, `/requests/new`, `/requests/<int:orid>`, `/requests/<int:orid>/print`, `/requests/<int:orid>/update`, `/requests/<int:orid>/add-line`, `/requests/<int:orid>/remove-line/<int:iid>`, `/requests/<int:orid>/cancel`, `/requests/<int:orid>/close`, `/requests/<int:orid>/receive` |
| Supplier settlements | `/settlements`, `/settlements/create`, `/settlements/<int:sid>`, `/settlements/<int:sid>/returns/add`, `/settlements/<int:sid>/returns/<int:rid>/delete`, `/settlements/<int:sid>/adjust`, `/settlements/<int:sid>/send`, `/settlements/<int:sid>/confirm`, `/settlements/<int:sid>/print`, `/settlements/<int:sid>/pay` |
| Finance | `/expenses`, `/expenses/add`, `/expenses/<int:eid>/edit`, `/expenses/<int:eid>/delete`, `/money`, `/money/add`, `/money/entry/<int:eid>/delete`, `/money/opening`, `/money/count`, `/cashbox`, `/cashbox/<day>`, `/cashbox/<day>/seed`, `/cashbox/<day>/entry`, `/cashbox/entry/<int:eid>/delete`, `/cashbox/<day>/count`, `/cashbox/<day>/verify`, `/cashbox/denom/<src>/<int:sid>` |
| Notifications/audit | `/notifications`, `/audit`, `/audit/<int:aid>/handled` |
| Tax/backups | `/tax`, `/tax/rate`, `/backups`, `/backups/make`, `/backups/download/<fname>`, `/backups/restore`, `/backups/restore-upload` |
| Advisor/market data | `/ask`, `/ask/prices`, `/ask/prices/<int:mid>/delete` |

Concept routes include more than 150 page/action registrations and are
grouped above by workflow. Consult the decorators and permission guards
in `concepts/app/app.py` for exact methods, endpoint names, parameter
types, and role access before wiring a migration.

## 10. Concepts schema and source map

### Concepts tables grouped by domain

The concepts database has its own schema in `concepts/app/app.py`. Its
tables include the following (some initialization code contains
idempotent/legacy declarations, so inspect the initializer for the
effective final schema):

- **Identity/configuration:** `users`, `roles`, `role_permissions`,
  `departments`, `areas`, `app_settings`.
- **Catalog/inventory:** `products`, `pack_dismissed`, `stock`,
  `stock_moves`, `stock_counts`, `stock_count_lines`, `price_history`,
  `supplier_state`.
- **Purchasing and planning:** `purchases`, `purchase_items`, `counters`,
  `order_requests`, `order_request_items`, `buy_form_tokens`.
- **Sales and delivery:** `orders`, `order_items`, `order_edits`,
  `order_payments`, `pay_form_tokens`, `delivery_attempts`,
  `delivery_handovers`, `offline_edit_log`.
- **Outlet/visit/risk:** `outlets`, `outlets_new`, `outlet_aliases`,
  `outlet_exchanges`, `outlet_dup_dismissals`, `visits`, `risk_marks`,
  `price_review_marks`.
- **Returns and suppliers:** `returns`, `supplier_returns`, `settlements`.
- **Finance:** `expenses`, `money_entries`, `cash_counts`,
  `cashbox_days`, `cashbox_entries`.
- **Operations/audit/advisory:** `audit_events`, `ask_market_prices`,
  `restore_form_tokens`.

The exact columns and constraints are source-defined and may evolve.
Inspect the concept schema initializer before writing migrations or
assuming a table's semantics. The concept app's schema is not compatible
with the live schema by name alone; map records and preserve identifiers,
history, and accounting meaning explicitly.

### Concepts page/template index

| Functional area | Templates |
|---|---|
| Shared shell/auth/navigation | `base.html`, `login.html`, `setup.html`, `_tabs.html`, `sw.js` |
| Overview/reporting | `dashboard.html`, `sales_dashboard.html`, `sales_report.html`, `analysis.html`, `profit.html`, `daily_file.html` |
| Catalog/products | `catalog.html`, `products.html`, `product_form.html`, `leader_prices.html` |
| Orders | `orders.html`, `order_form.html`, `order_detail.html`, `order_edit.html`, `invoice.html`, `_picker.html` |
| Delivery/field work | `delivery_board.html`, `delivery_dashboard.html`, `deliver_confirm.html`, `delivery_offline.html`, `gps_check.html`, `handover.html`, `visits.html` |
| Outlets/people | `outlets.html`, `outlet_detail.html`, `users.html`, `roles.html`, `role_edit.html`, `areas.html`, `departments.html` |
| Purchasing/buying | `purchases.html`, `purchase_form.html`, `purchase_detail.html`, `buy_list.html`, `buy_why.html`, `requests.html`, `request_form.html`, `request_detail.html`, `request_merge_choice.html`, `request_receive.html`, `request_print.html`, `settlements.html`, `settlement_detail.html`, `settlement_print.html` |
| Stock/returns | `stock.html`, `stock_count.html`, `stock_count_detail.html`, `expiry.html`, `returns.html` |
| Finance | `expenses.html`, `expense_edit.html`, `money.html`, `cashbox.html`, `cashbox_day.html`, `cashbox_denom.html`, `_denom.html` |
| Administration/insight | `notifications.html`, `audit.html`, `at_risk.html`, `settings_business.html`, `tax.html`, `backups.html`, `ask.html`, `ask_prices.html` |

---

# III. Migration and continuation guide

## 11. Live-vs-concepts feature crosswalk

| Capability | Live catalog | Concepts reference |
|---|---|---|
| Product catalog, search, product detail, images | Implemented | Implemented with broader pricing/pack relationships |
| Admin product management and Excel import/export | Implemented | Product/price management; separate schema/importer |
| Admin accounts and access | Configured owner plus staff accounts/custom roles; staff team and department labels | User accounts, built-in/custom roles, permissions, teams/departments |
| First-run setup | Optional one-time named owner setup, explicitly enabled by `GTM_ENABLE_FIRST_RUN_SETUP=1`; existing configured owner login remains supported | Setup wizard and initial owner creation |
| Buyer/shop portal | Outlet-scoped password and passkey sign-in, per-account/IP password and passkey-start throttling, owner-managed one-use enrollment links, a one-device limit with device naming/release/rebind, tier-filtered catalog, account-scoped order history, and encrypted offline order capture with reconnect sync; the server rechecks prices and availability at sync. Staff password login is also throttled per username/IP. | Outlet/shop sign-in, passkeys, and portal concepts |
| Language selector | English/Myanmar/Chinese; partial local UI translation | Translation helper/language selector; coverage varies |
| Public online sales orders | Implemented; current server pricing | Full invoice workflow, tiers, discounts, outlets, payments/editing |
| Offline sales | Encrypted PWA queue, snapshots, orders/visits, cumulative stock-shortage review | PWA catalog, own-order cache, offline order edits and overstock warnings |
| Outlets/aliases/visits/GPS | Structured profiles, aliases, visit history, optional GPS, visit analytics, exact name/alias and configurable proximity suggestions, dismiss/restore, confirmed audited merge, pin reset, and office reference pin settings | Office-location-based proximity checks and additional GPS workflows |
| Delivery | Assignment, partial delivery, stock posting, failure, cash handover, and configurable successful-delivery GPS mismatch review with rep/date filters (20–10,000 m, default 200 m) | Dispatch and offline delivery enhancements |
| Notifications | Permission-scoped cashbox/backup/delivery GPS alerts and owner audit queue; recent order edits with per-staff unread counts | Persistent notifications center and domain-scoped alerts |
| Stock ledger/counts/expiry/locations | Location-aware ledger/counts and transfers; per-staff location assignments for non-owner/non-finance users; purchase/delivery/return movements; return review and supplier settlement/returns are restricted to their linked stock location; dated batches show remaining stock and use earliest-expiry-first issue allocation | Hierarchical locations with explicit user scope and returns/damage workflows |
| Supplier purchasing | POs/partial receiving, demand buy list, supplier requests, settlements and supplier returns | Purchase checking, costs/FX, buy planning, requests/settlements |
| Customer payments/credit | Partial payments, outlet credit limits, due-date aging, payment promises and manually logged collection contacts | Automated reminder delivery and richer money/at-risk views |
| Cashbox/expenses/profit | Money book, cashbox count/dual verification, expenses by payment method, estimated margin | Cashbook, expenses, cashbox, profit |
| Reporting/analysis | Date/rep-filtered sales, product and field-visit analysis; monthly margin/expense insight, outstanding delivered-invoice review, and cost-change at-risk review | Sales/visit/product analysis, profit and at-risk views |
| Audit/notifications | Owner-only review feed aggregates catalog, order-edit, stock and finance records; handled markers are separate from source events | Broader audit/handled notices and order-edit notifications |
| Backup/restore UI | Owner-only verified snapshots, download, local/upload restore, safety snapshot and retention | Backup/download/restore routes and UI |
| Tax/advisor/market prices | Configurable sales-tax estimate, market-price notes, and partial guided Ask for sales, finance, receivables, at-risk orders and product price context | Tax page, market-price data, full guided Ask center |

## 12. Safe feature migration sequence

For each migration, define one workflow end-to-end before coding:

1. Identify concept source routes, templates, schema, role guards, and
   data lifecycle. Use the concepts app as behavioral reference, not as a
   drop-in module.
2. Write live-domain invariants and identify how existing live tables,
   offline IDs, product generations, stock ledger, and historical
   snapshots are affected.
3. Design an additive migration that works against an already populated
   live database. Back up the DB and test upgrade/rollback on a copy.
4. Implement server-side validation, authorization, idempotency, and
   transaction boundaries before connecting UI.
5. Implement the admin/mobile/public surface consistently. If a PWA
   asset changes, update the template, service-worker static list/cache
   version, and offline behavior together.
6. Add focused tests for authorization, replay, invalid input, failure
   atomicity, and existing-data compatibility; run the full suite.
7. Update this handoff and `md/project-structure.md` in the same change.
   Clearly mark any feature still partial or prototype-only.

### High-risk migration areas

- **Finance and accounting:** define balances, cash-vs-accrual meaning,
  payment lifecycle, exchange-rate treatment, rounding, cancellation,
  and who can approve before importing concept calculations.
- **Returns/settlements:** reconcile inventory movement and supplier
  liabilities in a single auditable lifecycle; don't double-decrement
  stock between return and settlement.
- **Roles/permissions:** replace the single-admin assumption throughout
  routes and templates; verify direct POST access, not only hidden UI.
- **Backup/restore:** test against corrupted, old, large, or incompatible
  DB files; take and validate a pre-restore snapshot; prevent path
  traversal; never overwrite production without an explicit confirmation.
- **Offline finance/delivery:** preserve queued records through app
  updates, retries, token revocation, conflicts, and device-storage
  eviction; do not trust device clocks, prices, user IDs, or GPS.
- **Outlet merge/GPS:** preserve all linked orders/visits/aliases and
  explain pin/reset effects.

## 13. Development, operations, and handoff checklist

- Start with `git status --short`; this worktree can contain substantial
  feature work. Never discard changes that are not yours.
- Do not commit DB files, uploaded workbooks, local backups, credentials,
  VAPID private keys, or device-specific data.
- Python dependencies are in `requirement.txt`. The Python test command
  is `python -m pytest -q`.
- For server-side changes, run targeted tests plus the full test suite.
  For JS changes, run `node --check` on each changed JS file and inspect
  the browser console when relevant. For docs-only changes, check
  Markdown structure/links and `git diff --check`.
- SQLite schema changes belong in `db.init_db()` migrations and should
  be idempotent. Test against a realistic pre-migration DB copy.
- Preserve product-generation identity and order snapshots when
  changing product, delivery, or history logic.
- Keep secrets in deployment environment configuration. Never paste
  values from `config.py` or deployment settings into this file.
- For a new session, read this handoff, `md/project-structure.md`, the
  relevant code/tests, and `git status`; do not rely on outdated README
  or the original concept app as proof of live behavior.
