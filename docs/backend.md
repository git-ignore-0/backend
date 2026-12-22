# Django Core

Django renders account pages and provides APIs for the public website, CMS, and Flarum. See [local setup, verification, and deployment](development.md).

## Find the source code

[config/urls.py](../config/urls.py) wires the API under `/api/v1/`. Read the URL definitions, views, and serializers for request and response formats and permissions. Read the services, models, and migrations for transaction behavior and data constraints.

| Domain | Entry points | Behavior and examples |
| --- | --- | --- |
| Accounts, OAuth, and user administration | [identity](../identity/), [OAuth views](../identity/oauth_views.py), [Admin API](../identity/admin_api.py) | [Lifecycle](../identity/services.py), [OAuth tests](../tests/test_oauth_contract.py) |
| Profiles and shipping addresses | [members](../members/), [shipping](../commerce/shipping.py) | [Shipping API tests](../tests/test_shipping_api.py) |
| Site settings, workshops, testimonials, and media | [content/urls.py](../content/urls.py), [serializers](../content/serializers.py) | [Publish service](../content/services.py), [Testimonials tests](../tests/test_testimonials_api.py) |
| Referrals, points, and rewards redemption | [referrals/urls.py](../referrals/urls.py) | [Ledger and redemption](../referrals/services.py), [Referral tests](../tests/test_referrals.py) |
| Catalog, shipping fees, and Store | [commerce/urls.py](../commerce/urls.py), [Store views](../commerce/store_views.py) | [Store service](../commerce/store_orders.py), [Workflow tests](../tests/test_store_workflow_v2.py) |
| Farms, supply sources, and inventory by batch | [farms/urls.py](../farms/urls.py), [serializers](../farms/serializers.py) | [Farm service](../farms/services.py), [Farm API tests](../tests/test_farms_api.py) |
| CSA memberships, payments, and selection rounds | [memberships/urls.py](../memberships/urls.py), [serializers](../memberships/serializers.py) | [Membership service](../memberships/services.py), [CSA rounds](../memberships/csa_rounds.py), [Round tests](../tests/test_csa_rounds.py) |

## Accounts and OAuth

- [`identity.User`](../identity/models.py) owns the Core UUID and account status. An account can access Core when `status=active` and `is_active=true`. Login accepts Vietnamese phone numbers and normalizes them to `+84…`.
- Web signup activates new accounts. Users who sign up as part of a valid public OAuth flow can be signed in automatically. Direct Core signup redirects to the login page. Password recovery uses the account's current verified email address. See [signup](../identity/signup.py) and [passwords](../identity/passwords.py).
- `/oauth/authorize` and `/oauth/token` use Authorization Code with PKCE. `GET /api/v1/me` requires an access token with the `profile email` scopes. `sub` is the Core UUID. The email can be `null`. CMS also requires the `content:manage` scope and the `website_admin` group.
- `identity.User` carries three administrator-only texts, `note`, `sales_rep` and `customer_support` (up to 1,000 characters each, no business logic). `POST /api/v1/admin/users` accepts them, `GET /api/v1/admin/users/<id>` returns them with `can_edit_internal_texts`, and `PUT /api/v1/admin/users/<id>/internal-texts` replaces them. The `PUT` body takes the three texts and the `expected_note`, `expected_sales_rep` and `expected_customer_support` values the draft started from; a stale draft gets `409 internal_texts_changed`, and protected or deleted accounts get `409 account_target_protected`.
- Use the [service](../identity/services.py) for account lifecycle changes so that Core writes the new status and the outbox entry in the same transaction. The public website, CMS, and Flarum each manage their own sessions.

## Admin dashboard

`GET /api/v1/admin/dashboard?locale=vi` returns one read-only overview. Send a Bearer
access token for an active Core account with scope `content:manage` and group
`website_admin`. The only optional query key is `locale`, exactly once if supplied,
`vi` (default) or `en`. Use no date, page, sort or Commerce version parameter.
The [view](../content/dashboard_views.py) sets `Cache-Control: private, no-store`
on success and DRF errors.

For DASHBOARD-02, allowlist only GET `admin/dashboard` in the Admin BFF with the
same query validation. Call `/api/backend/admin/dashboard?locale=vi` through the
existing authenticated session. Keep credentials on the server. Handle DRF
400 field errors (for example `{"locale":"Provide this parameter once."}`),
401 for missing, invalid or inactive credentials, 403 for insufficient scope
or group, 404 for an unknown path and 405 for other methods. DRF uses `detail`
for authentication, permission and method errors. Unsupported renderer formats
can fail negotiation before validation. Never turn a failed request into an empty overview.

Example response with illustrative values

```json
{
  "data": {
    "as_of": "2026-12-13T12:00:00+07:00",
    "today": "2026-12-13",
    "orders": {
      "today_count": 38, "pending_review": 12, "preparing": 8,
      "pending_delivery": 6, "shipping": 9, "delivered_unconfirmed": 3, "overdue": 2
    },
    "receipts": {
      "today_total_vnd": "590000",
      "days": [
        {"date":"2026-12-07","store_vnd":"0","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-08","store_vnd":"0","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-09","store_vnd":"0","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-10","store_vnd":"60000","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-11","store_vnd":"0","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-12","store_vnd":"0","csa_vnd":"0","store_refund_vnd":"0"},
        {"date":"2026-12-13","store_vnd":"90000","csa_vnd":"500000","store_refund_vnd":"0"}
      ]
    },
    "csa": {
      "active":126, "scheduled":19, "frozen":9, "purchase_pending_approval":4,
      "rounds":[{
        "id":"00000000-0000-4000-8000-000000000001", "name":"Đợt CSA 16/12",
        "status":"open", "opens_at":"2026-12-12T08:00:00+07:00",
        "closes_at":"2026-12-15T18:00:00+07:00", "delivery_date":"2026-12-16",
        "progress":null
      }]
    },
    "users":{"total":1248},
    "stock":{
      "pending_supply_requests":5,
      "out_of_stock_products":[{
        "product_id":"00000000-0000-4000-8000-000000000002",
        "name":"Cải ngọt", "sale_mode":"unit", "unit_label":"bó", "sellable":0
      }]
    }
  }
}
```

All keys shown are required. Only `receipts` and `progress` are nullable.
Counts and `sellable` are nonnegative JSON integers. IDs are UUID strings.
Names, labels and enums are strings. Dates use YYYY-MM-DD and timestamps use
offset-aware ISO 8601. The [projection](../content/dashboard.py) captures one
server instant (`as_of`) and uses its calendar date (`today`) in Asia/Ho_Chi_Minh.
Days include local midnight and exclude the following midnight. Live queues
have no date filter. The stock report's `one_snapshot` uses REPEATABLE READ
on outermost MySQL reads from the first statement. Nested calls inherit the
caller's isolation. A common clock alone gives no database snapshot guarantee.

| Field | Source and Admin destination |
| --- | --- |
| `orders.today_count` | Visible Store orders by `placed_at`, including backdated Admin entries on their placement day, CSA and cancelled orders. No placement-day link. Soft deletion excludes an order from all Dashboard queries. |
| `orders.pending_review`, `preparing`, `pending_delivery`, `shipping` | `/store-orders?status=<field>` using the same effective list predicate. Expired reselection on a published, uncancelled occurrence counts as cancelled without reconciliation. |
| `orders.delivered_unconfirmed` | `/store-orders?status=delivered&payment_status=unconfirmed`. |
| `orders.overdue` | `/store-orders?overdue=true` requires an undelivered order with a delivery date before today in Vietnam. Both reads exclude expired CSA reselections on published, uncancelled rounds from the deadline onward, even before worker reconciliation. Counts overlap. Never sum these counters. |
| `users.total` | `/users` without filters. Every Core User counts once, including suspended, deletion-requested and anonymized accounts. |
| `csa.active`, `scheduled`, `frozen` | `/csa-customers?membership_status=<field>` maps to Core `/api/v1/admin/users?has_csa_membership=true&include_csa=true&csa_status=<field>`. [Representative selection](../memberships/summaries.py) ranks active, frozen, then scheduled per user, including start-day rollover, exclusive term end and inclusive extension end. Ended and revoked representatives add nothing to these counters. |
| `csa.purchase_pending_approval` | `/csa-purchase-requests?status=payment_confirmed`. A buyer's transfer report awaits approval and contributes no receipts. |
| `csa.rounds` | Up to three published, uncancelled occurrences by delivery date, opening instant, UUID ascending. `scheduled` before opening, `open` from opening until just before closing. Link `/csa-rounds/<id>` with the occurrence UUID. The name is shared across languages. `progress` is always null because selection records do not establish the eligible population. |
| `stock.pending_supply_requests` | `/farm-supply-requests?status=pending`, no Farm filter. |
| `stock.out_of_stock_products` | Up to five products by localized name then UUID ascending. Link `/stock/products/<product_id>`. Uses new-order catalog v2 eligibility (active, eligible category ancestry, price cap, weight feature flag). Sale mode is `unit` or `weight`. Name falls back to the other language then SKU. Label is the current unit in the requested language. `sellable` is exactly 0 when [inventory capacity](../commerce/inventory.py) leaves no free stock at any Farm after allocations, write-offs and effective Store/CSA holds. Inactive Farms, removed supply and expired, future or cancelled batches provide no stock. An eligible product can have no active suppliers. As in Stock Ledger, only zero sellable stock qualifies. The sum across Farms is zero exactly when the largest free Farm quantity is zero. Positive stock below the purchasing minimum (e.g. 50 g remaining with a 100 g minimum) is excluded from this list. |

An empty bounded list is `[]`. Its length is not a total. Use the receipt KPI
and chart for information only. `store_vnd` and `csa_vnd` are money received;
`store_refund_vnd` is money refunded that day, and is not subtracted from them.
Neither includes shipping. The seven consecutive calendar days run oldest first
through today. Each amount is an exact nonnegative base-10 integer string in VND.
Format without coercing to JavaScript Number. `today_total_vnd` is the sum of the
last day's two received amounts. A day with no amount has `"0"` in that series.

- Store uses the receipt instant `payment_received_at` and the final `total_vnd`
  fixed at preparation, including applicable discounts, minus `shipping_fee_vnd`. Cash and bank
  receipts count once, on their original collection day, even if refunded later.
  Zero-charge quota and unconfirmed orders add nothing. Current orders require no
  action join. [Migration 0025](../commerce/migrations/0025_store_order_lifecycle.py)
  required an empty order table after removal of workflow versions in 0024.
  Unsupported imports from earlier schemas have no guaranteed reconstruction.
- A `refunded` Store order adds the same amount (`total_vnd - shipping_fee_vnd`)
  to `store_refund_vnd` on the day of `cancelled_at`, or of `returned_at` when it was
  returned. CSA refunds are not reported.
- CSA sums confirmed `CSAPurchasePayment.amount_paid` by `confirmed_at`, once per
  installment for online requests and manual assignments, independent of contract
  price. Neither the report time nor contract issuance supplies a receipt date.
- Show unavailable for both chart and total when `receipts` is null. This includes
  conflicting Store receipt timestamp/status, a missing confirmed amount, or a
  contract issued within the window without its owner's confirmed first payment.
  A CSA confirmation audit event in the window without a matching confirmed
  payment with an amount and timestamp also makes receipts unavailable, even
  for later installments on older contracts. Audit events only signal gaps.
  Contracts can predate payment schedules (memberships 0021). A membership
  alone or an older contract cannot date an undocumented collection.
  Never infer a payment or backfill on GET.

### Dashboard query costs and transaction boundaries

The Dashboard never invokes reconciliation. The Store list can reconcile visible
orders and the normal detail view can reconcile its order. The Dashboard and list
use the [same overdue predicate](../commerce/store_orders.py) before pagination.
The list also uses one captured instant for the filter and row flags. Read-only
order prefill preserves the source snapshot and excludes expired reselections
when calculating the delivery warning.

Count all users separately and rank memberships only for users present in the
membership table. Both queries run inside the existing read snapshot. This extra
count avoids most correlated lookups when membership is rare. It can cost more
when most users have memberships.

Stock uses keyset pagination on localized name and product ID. Read 100 products
first, then up to 1,500 on MySQL or 300 on SQLite to fit three sets of bound IDs.
Each batch uses one catalog query and one shared capacity query. Finding five
matches stops the scan. A full catalog can still be necessary. On a synthetic
5,000-product MySQL 8 catalog with stock everywhere, larger follow-up batches
reduced 18 sorts and capacity reads to five of each at higher peak memory cost.

The seven-day receipt checks use range indexes added by Commerce 0033,
Memberships 0054 and Identity 0010 on payment receipt, confirmation, contract
issuance and audit creation times respectively. These indexes reduce historical
scans but add write and storage cost. `returned_at` is indexed by Commerce 0037;
`cancelled_at`, also used for refunds, has no index yet. Plan for metadata locks and index build
time on populated tables. The migrations contain reversible index operations only.

During purchase confirmation, use the first payment from the validated, ordered
schedule in the same atomic block. Existing rows are locked and new rows belong
to that transaction. Expiry still locks owners before requests, rechecks ownership
and deadlines, then serializes coupon release against the usage ledger.

See [Dashboard API tests](../tests/test_admin_dashboard.py) for boundary and parity cases.

## Public content

CMS saves drafts and publishes through the API. Django checks versions where concurrent edits could overwrite one another. The public website reads the published projection. After the transaction commits, the publish flow sends a revalidation request to the website. Use API tests when changing the response data or publishing requirements.

## Store and CSA

Apply both voucher migrations before starting the new Backend. The two discount columns
default to zero in the database so older workers can still insert plain orders.
Drain old workers before enabling voucher checkout. They cannot prepare or cancel
discounted orders correctly.

Before rolling back Store vouchers, pause checkout and voucher writes. Migrations
`memberships/0053` and `commerce/0029` refuse reversal once an order has a code or
a Store usage exists, including cancelled orders. Keep the schema and roll forward
with a compatible fix in that case. The previous schema cannot represent the
discounted totals or preserve the usage history.

| Flow | Behavior to preserve |
| --- | --- |
| Public catalog list | `GET /api/v1/public/store-products` takes `sort=name` (default, localized name A–Z), `price_asc` or `price_desc`, ties broken by `id`. Products with a nonzero `max_order_quantity` (stock reaches the minimum order today) come first, then the rest in the same order, before paging; `meta.total` counts both. Capacity is computed in Python, so each request reads every match. `sort=default` is the legacy name of `name`, kept for clients deployed before the change. See [tests](../tests/test_public_store_catalog_api.py). |
| Admin product list | `GET /api/v1/admin/store-products` also takes `stock_status=in_stock\|out_of_stock\|all` (default `all`, [stock_status.py](../commerce/stock_status.py)). Stock is today's free stock, not the delivery date's: the most one Farm has that no order or CSA hold takes (`inventory_capacity`, as for the Farm suggestion). `in_stock` is above zero in base units, so a fully held product is `out_of_stock`. The filter runs before paging, keeps the requested order and `meta.total` counts the kept products; capacity is computed in Python, so a filtered request reads every match, and its contract 2 items carry `available_quantity` and `max_order_quantity`. Sending a value other than `all` with `product_ids` is a 400, so a check of chosen products never drops one. Release Core before a CMS that sends the parameter. See [tests](../tests/test_commerce_catalog_api.py). |
| Store checkout | Core calculates prices, shipping fees, and benefits from current data. Orders store a snapshot. A guest with a live lookup session may cancel a waiting `customer` order with `POST /api/v1/public/store-order-lookups/cancel` (`idempotency_key`). A signed-in buyer may send one `coupon_code` (a code of scope `store` or `both`) to the quote and the checkout; guests get `coupon_authentication_required`, and CSA round orders take no code. An Admin may send the same `coupon_code` in the quote and creation bodies of a `preparing` order for a signed-in buyer (a guest or `delivered` order is a 400 on the field): the same checks, rolling-limit-free, run on the order's own goods total after the Admin's price edits, the code row is locked last, it is part of what the confirmation signs, and the quote and the order carry `coupon` and `discount_amount_vnd`. Creation takes the use and any cancellation gives it back (Commerce migration 0035 lets `source=admin` orders hold a code; see [Admin tests](../tests/test_admin_store_order_coupon.py)). The discount applies to the cash goods (`subtotal_vnd`), never to points or shipping: `total_vnd = subtotal_vnd - discount_amount_vnd + shipping_fee_vnd`. A percentage rounds half up and keeps the code's maximum; a fixed amount above the goods takes all of the goods; a discount of nothing is `coupon_invalid_value`. Quotes return `coupon` (`code`, `discount_type`, `discount_value`, `maximum_discount_amount`, or null) and `discount_amount_vnd`; order payloads also return `ordered_discount_amount_vnd`. The order keeps those terms, so later edits of the code do not change it, and `prepare` recomputes the discount on the prepared goods without applying `minimum_amount` again. Checkout takes one use (one per person and code, shared with CSA purchases) and any cancellation gives it back. Quote and checkout share a rolling limit of 30 requests carrying a code per minute per signed-in user. Workers serialize these requests on one StoreVoucherWindow row per buyer, keeping only the last 30 timestamps. Guest requests with a code use the local IP throttle and cannot look up codes. See [voucher tests](../tests/test_store_vouchers.py). Checkout, guest lookup, and order retrieval for signed-in customers have separate access controls. A buyer may cancel only while the order is `pending_review`, and never an Admin-created or CSA round order. |
| Retail and batch orders | Every order has a `source` (`customer`, `admin`, `csa_round`) and follows one flow: `pending_review` → `confirm` → `preparing` → `prepare` → `pending_delivery` → `start-delivery` → `shipping` → `deliver` → `completed` (`delivered` only while the payment is still `unconfirmed`, then `record-payment` → `completed`). Each action is `POST /api/v1/admin/store-orders/<order>/<action>` with an `idempotency_key`; a replay with the same key returns the same receipt. Payloads list `allowed_actions` (`confirm`, `prepare`, `start_delivery`, `deliver`, `record_payment`, `cancel`, `change_delivery_date`, and `delete` for `source=admin`), so clients never infer them from the status; `ORDER_ACTION_STATUSES` and `SOURCE_EXCLUDED_ACTIONS` in the service hold the rules. Confirming keeps the stock and quota the order holds; a CSA order confirms only while its selection is `locked` or `confirmed`. Only a `preparing` order gets Farm eligibility and a suggestion in `source_inventory`; before that `allocation_suggestion` is empty and `suggested_farm_id` null. `prepare` takes `lines[]` (`line_id`, `quantity`, `farm_id`), every line once: the prepared quantity is at least 1 and at most 999 units or `MAX_BASE_QUANTITY` for a weighed line (`store_prepare_quantity_invalid` with `line_id` and `maximum_quantity`), so it may exceed what was ordered while the Farm's free stock lasts (otherwise `store_allocation_stale`). A lowered line gives up its cash part first. Units above the ordered quantity of a line that paid in points spend the buyer's points first (the membership that paid the order, at the line's ordered points per unit, oldest cycle quota first, lines of one group sharing from the top, including the points the order's lowered lines give up; the units it ordered in cash stay cash), and the rest are paid in cash at the ordered price; a line that ordered no points never takes any. Store orders add those points to the line's holds and spend them with the rest; CSA round orders record them in the new usage. Prepare locks those quota rows with the order's own, in pk order, and the action context keeps them as `extra_quota`. A membership no longer active today gives no points (see the [quota tests](../tests/test_admin_store_order_quota.py)). The total is recalculated with the shipping fee as placed; an order that owed nothing (points only, or a CSA round order) and now owes cash becomes `payment_status=unconfirmed`. Commerce migration 0038 dropped the database checks that kept prepared lines and totals within the ordered ones and kept CSA round orders free; it cannot be reversed once an order was prepared above its ordered quantity. It takes the stock from the batches of that Farm selling today and releases every hold of the order, so what was not prepared goes back on sale. A missing or unknown line is `store_allocation_incomplete`; a Farm that cannot fill a line is `store_allocation_stale` with `line_id`, `farm_id`, `product_id` and `available_quantity`. The ordered numbers stay in `ordered_quantity`, `ordered_quota_quantity`, `ordered_cash_quantity`, `ordered_cash_subtotal_vnd`, `ordered_subtotal_vnd` and `ordered_total_vnd`, so payloads show the ordered and the prepared numbers. A CSA order that prepares less reverses its usage and records a new one for what was prepared. `cancel` (`reason`) works up to `shipping` for every source and returns everything taken from stock to the same batches as `restock`, with the quota or CSA usage still unspent. `delivery-date` (`delivery_date`) changes the date until `pending_delivery`, except for CSA round orders. `record-payment` works from `pending_delivery`, `shipping` and `delivered` while `payment_status=unconfirmed`; it takes `payment_method` `cash` or `bank_transfer` and an optional `note`, records the full total, and cannot be undone; it completes the order only when it was `delivered`. `cancel` also takes `refund_confirmed`: a `received` payment needs it (`store_refund_confirmation_required`) and becomes `refunded`; the method stays. Delete is refused for `received`/`refunded` orders (`store_order_delete_paid`). While `payment_status=unconfirmed` and the status is `pending_delivery`, `shipping` or `delivered`, order payloads carry `payment_qr` (bank, account, `amount_vnd`, `transfer_content` = the order `reference_code`, `qr_payload`) built from the current `MembershipPaymentSettings` (null without payment settings, never stored); the Admin list omits it. A CSA round order copies the round's `delivery_date` when it is created (a round with selections cannot change its date). Order payloads carry `is_overdue`. Admin lists filter by `source` and `overdue=true` (delivery date before today in Vietnam, status before `delivered`). An order with nothing to pay, a CSA round order included, becomes `completed` on delivery; its CSA selection stays `delivered`. Orders never expire. Admin lists sort before paging with `sort=<column>_<asc|desc>`, ties broken by `id` in the same direction ([sorting.py](../config/sorting.py)): orders by `created` (`placed_at`, default `created_desc`), `recipient` (full name saved on the order), `delivery_date` (orders without one last) and `total`; `GET /api/v1/admin/store-products` by `name` (in `locale`, default `vi`, falling back to the other language), `price` and `updated` (most recently updated first without `sort`); `GET /api/v1/admin/users` by `name` and `created` (default `created_desc`). Unknown values are a 400. There is no transfer report, refund, manual restock or `workflow_version`. Orders hold no bank snapshot or `transfer_content`. Referral rewards are evaluated when the order becomes `completed`, with the 300,000đ threshold read from the cash goods as ordered (`ordered_subtotal_vnd`, before any discount or shortage). See [store_orders.py](../commerce/store_orders.py) and the [workflow tests](../tests/test_store_workflow.py). |
| Internal order notes | Admins can use `POST /api/v1/admin/store-orders/<order>/edit-note` on any visible order with `edit_note` in `allowed_actions`. Send `admin_note` (up to 500 characters, empty to clear; older notes may be longer), `expected_updated_at` from the opened detail and an `idempotency_key`. Reload on a 409 conflict. Apply Commerce migration 0030 and release Core before the CMS. Rollback is blocked while customer or CSA orders have internal notes. |
| Order note (`customer_note`) | The buyer's own note, up to 120 characters (counted as code points, CRLF/CR become LF, outer whitespace is trimmed, a blank note is no note and is dropped before the fingerprint and confirmation). Optional on `POST /api/v1/public/store-checkouts` and on the Admin quote and create bodies, where it is part of what the confirmation signs; it is never sent to the price quote and never edited afterwards. Strings only: other types are a 400 on the field. `order_payload` omits it unless the caller passes `with_customer_note`: only the order's verified buyer (checkout and cancel responses, self detail, guest token, a guest's verified lookup) and the Admin detail carry it. Lists and share links never do. It is separate from `admin_note`. Apply Commerce migration 0034 (the column has a database default, so workers from before it keep inserting orders) and release Core before the CMS and the website; rollback is blocked while any order holds a note ([tests](../tests/test_store_customer_note.py)). |
| Order creation from CMS | The Admin records an order (`source=admin`) at the status they pick: `initial_status` `preparing` or `delivered`. `preparing` holds stock on the Farm in each `lines[].farm_id` and is then prepared like any order (`confirmed_at` is `placed_at`); `delivered` writes a delivered order without touching stock and waits for the payment like any delivered order (a zero total is `completed` at once). The payload has `source`, `admin_initial_status` and `creation` (`actor_id`). `placed_at`, `delivered_at` and the status-specific dates are validated in Vietnam time; delivery of a `preparing` order may be any day from today (or from the placement day), with no 7-day limit, and is checked again after the receipt is claimed. A quote may omit `unit_price_vnd`, `shipping_fee_vnd` and `farm_id` to get suggestions (including per-line `farms` and `suggested_farm_id`); creation requires all of them. `POST /api/v1/admin/store-orders/farm-options` (`locale`, `lines[].product_id`, `quantity`, `sale_mode` under contract 2) lists the same `farms` and `suggested_farm_id` per line from Products and quantities alone, so the create form can offer Farms before the buyer and delivery date: stock comes from the batches selling today, as everywhere in Core (see [tests](../tests/test_admin_store_order_farm_options.py)). It also takes `buyer_user_id` and per-line `use_quota`; lines sending the key get `quota_eligible`, `quota_quantity` and `quota_units` as a preview that never rejects points (an ineligible line is simply cash). A `preparing` order's quote and creation lines may send `use_quota` (not allowed for `delivered`) to pay with the buyer's CSA points, split by the same `allocate_quota` as checkout: whole units paid in points, the rest at the entered `unit_price_vnd`, lines of one quota group sharing its balance from the top, as of today whatever `placed_at` or `delivery_date` say. Only lines that send the key get `quota_quantity` and `quota_units` back (plus `quota_eligible` in quotes), so clients that never send it see the same response. `use_quota=true` without an active membership, or for a Product without a quota group, is `store_quota_unavailable`; points that changed since the quote are `store_requote_required`. Creation holds the points like a checkout, and prepare, cancel and delete spend or return them the same way ([tests](../tests/test_admin_store_order_quota.py)). The shipping fee stays the Admin's. Customers cannot cancel an Admin-created order. Every order has one `placed_at` (the placement date: now for customer orders, the admin-entered date for Admin-created orders; `created_at` stays the time the system wrote the row). Migration `0022` backfilled `placed_at` from `created_at`. Order lists sort by `placed_at`. Admin-created orders store the creation key in `create_idempotency_key`, so a public checkout reusing it is `store_idempotency_conflict`. `admin_note` is stored apart from `reconciliation_note` and appears only in the admin order detail, never in customer, list or share payloads. The [service](../commerce/admin_store_orders.py) and [tests](../tests/test_admin_store_order_creation.py) cover quotes, receipts, and recovery when the result is unknown. The MySQL race test for Admin-created `preparing` orders is still missing. |
| Saved guests | `GuestContact` is the Admins' shared list used to fill in guest orders; orders keep their own snapshot and never point to it. `GET`/`POST /api/v1/admin/store-guest-contacts` (`search` by name or phone, `page`, `page_size` up to 50) and `PATCH`/`DELETE /api/v1/admin/store-guest-contacts/<id>` require a website admin. Writes send all of `recipient_name`, `phone_number`, `province_code`, `ward_code`, `address` and follow the guest-order rules for phone and supported area. One entry per phone: `store_guest_contact_exists` (409) on write, `store_guest_contact_not_found` (404). Order creation also accepts `save_guest_contact` (guest orders only, not in the quote): it saves or overwrites the entry for that phone in the order's transaction; a replay writes nothing. Apply Commerce migration 0036 and release Core before the CMS. See [guest_contacts.py](../commerce/guest_contacts.py) and [tests](../tests/test_store_guest_contacts.py). |
| Deleting Farm supply | Delete is for data created by mistake; anything that was used is deactivated or removed instead. A batch is untouched while it is `upcoming` or `active`, belongs to the current supply generation, and has no allocation, movement, write-off or approved supply request item (`deletable_stock_batch_q`, `stock_batch_records_q` in [farms/stock.py](../farms/stock.py)); batch payloads expose `deletable`, false for a current batch that orders or CSA need (deleting it would be `stock_reserved`). `GET /api/v1/admin/farms/<farm>/products/<product>/batches/<batch>` reads one batch of the current or an earlier generation, with its Farm read up front so a Farm deleted mid-read cannot raise a 500 (404 once deleted; like the list, a v1 client gets `commerce_contract_upgrade_required` for a weight batch or a pack that differs from the product's), so the CMS settles an unconfirmed delete or reloads a batch after a conflict without paging. `DELETE /api/v1/admin/farms/<farm>/products/<product>/batches/<batch>` (`version`) deletes an untouched batch and returns 204; it rejects `stock_batch_in_use`, `stock_batch_expired`, `stock_batch_cancelled`, `farm_product_removed` and `stock_reserved` when other batches cannot cover what orders or CSA hold. `DELETE /api/v1/admin/farms/<farm>/products/<product>` (`expected_link_id`, `expected_version`) deletes a link with its untouched batches; editing a batch raises the link `version` too, so a confirmation made before the edit is a `farm_product_version_conflict`; `GET /api/v1/admin/farms/<farm>/products/<product>` exposes `can_delete` and `blockers.delete` (`farm_product_in_use` with `reasons`, or the removal blocker when the link still supplies stock that orders hold; a link with no current stock and no hold of its own is never blocked by a shortfall elsewhere). A Farm is deleted with its links and batches only when all of them are untouched, and only with the `expected_revision` its detail's `capabilities.delete.revision` showed (a hash of its links' versions, which change when a link is added or removed and when a batch is received, edited or deleted; otherwise `farm_product_changed`); deleting or deactivating a Farm is `stock_reserved` only for products it currently has stock of, or holds placed at it, never for a shortfall it cannot cause; reasons are `stock_history`, `store_order`, `legacy_supply`, `farm_supply_request`, `supplying_product` (CSA hold) and `stock_reserved`. Every deleted batch, link and Farm writes a `ContentAuditLog` row (`farm.stock_batch.delete`, `farm.product.delete`) with what it was. The Farm product list adds `sellable_quantity` per row: free stock after order and CSA holds, the same number as the ledger `sellable` (0 for a removed link); the page and its stock are read on one snapshot and one clock. There is no source history endpoint; lifecycle events stay in `ContentAuditLog`. See `supply_deletion_reasons` in the [Farm service](../farms/services.py) and [tests](../tests/test_farm_stock_batch_delete.py). |
| Farmer Web | `GET /api/v1/farmer/products` (Farm token) takes `search`, `page` and `category_id`; the category filter matches subcategories too, like the Admin receipt list. Supply request lists keep `page` only. See the [tests](../tests/test_farm_product_linking.py). |
| Inventory and fulfillment | Farm owns supply. Store holds stock by product and Farm when an order is placed, and records inventory movements by batch when an order is prepared or returns stock. The catalog supports UNIT and WEIGHT. Use the [workflow test](../tests/test_store_single_farm_approval.py) when changing allocation. Stock that leaves a batch without a sale is a `FarmStockWriteOff` row: `expired` and `cancelled` come from the daily `close_stock_batches` worker, using the same rule as the batch `status` (a batch of a removed product or earlier generation that ended before the removal day is `expired`, otherwise `cancelled` on the removal day), `damaged` and `lost` from `POST /api/v1/admin/farms/<farm>/products/<product>/batches/<batch>/write-offs` (`version`, `kind`, `quantity`, `reason`, `idempotency_key`; rejects `write_off_exceeds_remaining` and `stock_reserved`; admin permission is checked again after the locks, as for deleting a batch, a link or a Farm; a replay returns the recorded write-off only for the same unit, else `idempotency_conflict`). The worker dates late returns and closing write-offs by the day it acquired the locks, and the migration preflight subtracts write-offs from coverage (none before farms 0011, so the check also runs ahead of the upgrade). Net sold at the closing day is read in statements of `NET_SOLD_CHUNK` batches. A batch's remaining stock is quantity minus net sold minus written off; batch payloads expose `written_off_quantity`. See the [write-off service](../farms/write_offs.py) and [tests](../tests/test_farm_stock_write_offs.py). Write-offs never take effect before the batch `start_date`. A batch's `status` is `upcoming`, `active` or `expired` by its dates, or `cancelled`; a batch of a removed product or an earlier supply generation is `cancelled` unless it ended before the removal day (re-adding the product records that removal on the earlier supply's batches as `retired_at`, so their status and closing day stay fixed; only an earlier supply re-added before `retired_at` existed and with no removal in the audit log falls back to today). The batch list `GET /api/v1/admin/farms/<farm>/products/<product>/batches` (`scope`, `page`) also takes optional `start` and `end` together, keeping batches whose `start_date`–`end_date` overlaps the period; one without the other, or `end` before `start`, is a 400. Reports: `GET /api/v1/admin/stock-history` (optional `farm_id` and `product_id`; without either it covers every Farm and product, for `/stock`; `type` (one or comma-separated), `start`, `end`, `page`; 30 events per page, newest first, filtered before paging; dated like the ledger, so a period shows the events behind its numbers) and `GET /api/v1/admin/stock-ledger` (`start`, `end` up to 366 days, `group=product\|farm`, `farm_id`, `product_id` (required with `group=farm`, where `farm_id` narrows the rows to one Farm), `search`, `sort=name_asc\|name_desc`, `page`; an unknown `product_id` with `group=farm` is a 404). `stock_status=in_stock\|out_of_stock\|all` (default `all`, [stock_status.py](../commerce/stock_status.py)) keeps rows by the period's `closing` (`in_stock` above zero, `out_of_stock` zero or below) before pagination, so `meta.total` counts the kept rows; sending it with `group=farm` is a 400. The ledger sorts before pagination by Vietnamese name (default `name_asc`), keeping the current unit first among the rows of one product or Farm. The legacy `name` selects `name_asc`; the waste-rate sort and the `waste_rate`, `meta.high_waste_rate` and `summary.high_waste` fields no longer exist. `waste` and `waste_*` are still accepted and read as `name_asc`, so an Admin tab opened before the deploy keeps loading its list, but that tab must reload to read the new payload. Both reports accept an optional `category_id` UUID matching products currently in that category or its descendants. Report periods and batch dates must fall between 2000-01-01 and 2099-12-31 (`STOCK_DATE_MIN`, `STOCK_DATE_MAX` in [farms/stock.py](../farms/stock.py)); batches stored outside that range before the check still break reports. A ledger row balances `opening + received - sold + returned - write-offs = closing`, dating receipts by `start_date`, movements by their Vietnam-time creation day and write-offs by `effective_date` (an expired batch is written off on its last selling day, `end_date`, though the nightly run records it after midnight; migration farms 0013 moved the rows written the day after); `reserved` and `sellable` are current values; a Farm keeps its `reserved` after its stock runs out. `unclosed` (on rows and `group=farm` totals) is what closed batches still hold until the nightly `close_stock_batches` writes it off, counting only batches received and closing by `end`, so a period that ends on a batch's last day is flagged until the run writes it off; for a period that ended before today it counts only what the batch held at its closing day, because units returned later are written off on the day the run finds them. Both report requests, including their product read for the 404 and contract check, run on one snapshot (REPEATABLE READ on MySQL), so totals, pages and labels come from the same moment. Rows are also split by the unit stored on their batches (`unit`: `sale_mode`, `unit_size`, `unit_label_vi`, `unit_label_en`), compared exactly (labels differing only by accent or case stay apart, also under MySQL collations), so a product that changed its sale mode keeps earlier batches on their own row and units are never added together; current stock is shown only on the row in the product's current unit. `meta.summary` covers every matching row: with `group=product` it is empty, because units differ between products and nothing adds up across rows; with `group=farm` it includes the `product` label (with `unit_size`, so a pack size sharing a label is told apart), `totals` (one total per unit with the product's current unit first) and `farms`: every Farm with batches of the product plus every Farm supplying it before its first batch, whatever `farm_id` narrows the rows to, each with `supplying` and current `stock` (units at the Farm, held or free), for the Farm picker; and `stock` (`reserved`, `sellable`) for the whole product, including holds not yet placed at a Farm. See the [ledger service](../farms/ledger.py) and [tests](../tests/test_farm_stock_ledger.py). |
| Returning a completed order | An order gets at most one return request. The buyer's account sends `POST /api/v1/store-orders/<order>/return-request` (multipart: `idempotency_key`, `reason` up to 1000 characters, 1 to 3 `images`) while the order is `completed` and less than 48 hours have passed since `delivered_at`; codes `store_return_exists`, `store_return_window_closed`, `store_return_image_invalid`, `store_order_state_conflict`. Buyer payloads list `request_return` in `allowed_actions` when this is possible and carry `return_request` (`status` `pending`, `approved` or `rejected`, `reason`, `rejection_reason`, `created_at`, `decided_at`, `refund_vnd`, `images[].url`). Pictures are stored like other media, at unguessable public URLs. The Admin decides with `POST /api/v1/admin/store-orders/<order>/return/approve` (`idempotency_key`, `allocations[]` of `allocation_id` and `disposition` `restock` or `discard`, every batch still holding goods exactly once; `reason` only when the buyer has no account and so no request; `refund_confirmed: true` when money is refunded, else `store_refund_confirmation_required`) or `/return/reject` (`idempotency_key`, `reason`); actions `approve_return` and `reject_return`. The detail payload carries `return_preview` (`refund_vnd`, `quota_units`, `referral_points`, `allocations[]` with `can_restock` and `blocked_reason` `expired` or `cancelled`) while approval is possible. Approval is one transaction: every batch gets a `restock` movement with `cause="order_returned"`, a discarded one then a `damaged` write-off; a closed batch can only be discarded (`store_return_restock_closed_batch`, `store_return_allocation_incomplete`); CSA points go back as on cancellation; an earned referral reward is debited in full, even below zero, and its milestone can be earned again; `refund_vnd` is `total_vnd - shipping_fee_vnd` of a received payment, which becomes `refunded` when that is above zero; the discount code stays used; the order becomes `returned` and every order payload carries `returned_at` (guests and share links see it, never `return_request`). An order with a return request cannot be deleted. Rollout: Backend, then the website (which must accept `returned` and negative point balances), then the CMS. See [store_returns.py](../commerce/store_returns.py) and [tests](../tests/test_store_returns.py). |
| Deleting Admin-created orders | `POST /api/v1/admin/store-orders/<order>/delete` (`idempotency_key`) soft-deletes an order with `source=admin` and returns `{"data": {"id", "deleted": true}, "meta": {"action_receipt"}}`; a customer's order is `store_order_delete_forbidden` (409), and an order whose referral points were credited is `store_order_delete_rewarded` (409; Admin-created orders are never eligible for referral points, so this only guards older rows). Admin access is checked again after the locks (403). It is for orders created by mistake: holds are released, and stock the order took returns to its batches as `restock` movements with `cause="order_deleted"`, whatever its status (a delivered order included), through the cancellation resources path; an order cancelled earlier, and an order recorded as `delivered` (which must stay delivered), is only hidden. The order becomes `cancelled` with `deleted_at` and `deleted_by`, records a `delete` action and a `ContentAuditLog` row (`store_order.delete`). `StoreOrder.objects` excludes deleted orders, so every list, detail and action reads them as 404 with `store_order_not_found` (`StoreAPIView` also maps an order deleted between two reads to that 404); `StoreOrder.all_objects` and related lookups (`line.order`) still reach them, and a replay of the same key returns the same receipt; on a deleted order the replay or 404 comes before the weight-contract check. `StoreStockMovement.cause` has a database default, so an older worker can still write movements during a rollout. There is no restore. A deleted order can still block deleting a product, a Farm link or a Farm (it is stock history): blockers name a shown order first and flag a deleted one with `deleted: true` (`store_order_reference`) so clients do not link to it. Stock history events carry `order.deleted` and `cause` (`order_deleted` or null); the sale stays in the ledger and the deletion shows as a return. See `delete_store_order` in [commerce/store_orders.py](../commerce/store_orders.py) and [tests](../tests/test_store_order_delete.py). |
| CSA membership purchases and selection | A membership is linked to a Core User and tracks quota and usage history. CSA rounds and Store share inventory sources and debit quota through orders. Admin can read usage history at `GET /api/v1/admin/memberships/<id>/history` and members can read their own at `GET /api/v1/memberships/usage`. Both include historical manual entries. A signed-in member buys with `POST /api/v1/public/csa-purchase-requests` (optional `coupon_code`): the request is `pending`, takes the member's only open slot, holds the voucher and carries the bank snapshot, and `POST /api/v1/public/csa-purchase-requests/<id>/confirm-payment` reports the transfer. The owner reads `GET /api/v1/csa-purchase-requests` (paged, newest first) and `GET /api/v1/csa-purchase-requests/<code>`, which adds `allowed_actions` and, while the request is open, a `payment` block with the bank details and QR. `POST /api/v1/csa-purchase-requests/<code>/cancel` closes a `pending` request as `expired` with `expired_reason` `customer_cancelled` (a lapsed one keeps `request_expiry_elapsed`), frees the slot and releases the voucher; repeating it returns the stored request, and a request past `pending` is `csa_purchase_request_not_pending`. See the tests for [membership purchases](../tests/test_csa_purchase_api.py), [the owner's request lifecycle](../tests/test_csa_purchase_lifecycle.py) and [selection rounds](../tests/test_csa_rounds.py). |

The [admin order detail endpoint](../commerce/store_views.py) includes `buyer_user_id` (`null` for guests). CMS requests `?prefill=1` on that endpoint to load a duplicate's source data without reconciling the source order's CSA reservations.

## Product subtitles

Commerce products have an optional plain-text `ProductTranslation.subtitle` for each language (`vi`, `en`), separate from `short_description`. The write serializer trims surrounding whitespace and accepts at most 150 Unicode code points. Omit the key to preserve the existing subtitle of a submitted translation; send `""` to clear it. `null` is invalid. The existing translation-array replacement semantics remain unchanged.

Admin product list/detail responses include `translations[].subtitle`; public Store list/detail responses include a root `subtitle` from the same translation selected for `name`, for Commerce contracts 1 and 2. An empty subtitle does not fall back independently to another language. Category and quota-group payloads are unchanged. See the [subtitle contract tests](../tests/test_product_subtitles.py).

Migration `0027_producttranslation_subtitle` gives existing rows an empty subtitle and retains a database default so older workers can still insert translations. The request serializer deliberately has no default for this field: old creation-receipt fingerprints and partial updates must retain their original meaning. Subtitle edits use the existing product version and catalog/detail revalidation flow. Deploy the migration and Backend before consumers; code rollback can retain the column, while reversing the schema migration removes subtitle data. Follow the workspace Backend deployment runbook for the release procedure.

For idempotent writes, test the initial request, a retry with the same key, and a conflicting payload. Test on MySQL when changing row locks, lock ordering, or migration rollback. The Backend runbook in the workspace repository defines the release procedure and requirements.

## CSA purchase transactions

[Purchase services](../memberships/purchases.py) own the atomic block for each
transition. Read candidate IDs without locks. Acquire the necessary User locks
in UUID order before locking the purchase request. Approval locks the buyer
exclusively and a distinct actor for shared read. Rejection and refund use
shared User locks. Customer reporting and cancellation lock the buyer
exclusively. Creation includes the previous owner of a reassigned phone's open
slot before locking the shipping address and catalog. If a different owner
appears during the wait, leave that slot intact and report the existing
conflict. Recheck ownership, permissions and transition eligibility against
locked state where required.

[Expiry](../memberships/expiry.py) uses the same order because clearing the
unique user/open-slot entry can acquire an implicit User foreign-key lock in
InnoDB. The worker selects the earliest due candidates at a fixed cutoff,
then locks owners and requests in primary key order per batch. Ignore changed
ownership and recheck open status and deadline under the request lock. Acquire
all required coupons in primary key order before updating usage. Do not take
new owner or request locks after locking a coupon.

- Use `expire_csa_purchase_request_if_due` for a standalone lookup. It owns an
  atomic block and joins any outer transaction. Callers already holding the
  owner and request locks use `expire_locked_request` with that locked instance.
  Never start with a request lock and then ask the standalone helper to lock
  its owner.
- Expiry, open-slot release, voucher release and audit commit together once.
  Services raise `PurchaseRequestExpired` after leaving their atomic block.
  An outer transaction still controls the actual commit. Do not let that
  business error roll back an outer transaction if expiry must persist.
- Reporting a transfer does not confirm a receipt. Approval commits the first
  confirmation with membership and contract issuance. Replaying a completed
  approval returns the existing records. Repeated rejection or refund returns
  the stored outcome without a second audit or voucher release.
