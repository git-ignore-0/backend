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
- Use the [service](../identity/services.py) for account lifecycle changes so that Core writes the new status and the outbox entry in the same transaction. The public website, CMS, and Flarum each manage their own sessions.

## Public content

CMS saves drafts and publishes through the API. Django checks versions where concurrent edits could overwrite one another. The public website reads the published projection. After the transaction commits, the publish flow sends a revalidation request to the website. Use API tests when changing the response data or publishing requirements.

## Store and CSA

| Flow | Behavior to preserve |
| --- | --- |
| Store checkout | Core calculates prices, voucher discounts, shipping fees, and benefits from current data. Orders store a snapshot. Checkout, guest lookup, and order retrieval for signed-in customers have separate access controls. |
| Retail and batch orders | Consumers read `workflow_version` and capabilities from the API. Preserve the behavior of legacy and CSA orders when changing the workflow. |
| Order creation from CMS | `kind=new\|historical\|recorded`. New orders follow the current checkout flow and deadlines. Historical orders record outcomes that already occurred. `recorded` starts at the status the admin picks (`initial_status`: `payment_pending`, `pending_delivery` or `delivered`) and then follows the usual lifecycle; only the starting state differs, and recorded orders never expire or auto-cancel. Waiting orders take stock from the Farm in `lines[].farm_id` through the normal approval,, `pending_delivery` also records the payment as a bank transfer, and `delivered` writes the finished order without touching stock. `placed_at`, `delivered_at` and the status-specific dates are validated in Vietnam time; delivery of a waiting order may be any day from today, with no 7-day limit. A quote may omit `unit_price_vnd`, `shipping_fee_vnd` and `farm_id` to get suggestions (including per-line `farms` and `suggested_farm_id`); creation requires all of them. Customers cannot cancel a recorded order; every order always has a `payment_method` (default `bank_transfer`, even at zero total, in every customer, share-link, quote and admin payload); only an admin recording a delivered order may choose `cash`, and `mark_payment_received` only overrides it when given a method. Every order has one `placed_at` (the placement date: now for customer orders, the admin-entered date for recorded orders; `created_at` stays the time the system wrote the row). Migration `0022` backfilled `placed_at` from `created_at` and added a constraint: an order with transfer details (reference code and bank snapshot) must be a bank transfer. From 23:30 Vietnam time a `payment_pending` order must be delivered the next day or later. Order lists sort by `placed_at`. Admin-created orders store the real creation key in `create_idempotency_key`. `admin_note` is stored apart from `reconciliation_note` and appears only in the admin order detail, never in customer, list or share payloads. The [service](../commerce/admin_store_orders.py) and [tests](../tests/test_admin_store_order_creation.py) cover quotes, receipts, and recovery when the result is unknown. The MySQL race test for recorded orders is still missing. |
| Inventory and fulfillment | Farm owns supply. Store reserves stock and records inventory movements by source when approving an order or returning stock. The catalog supports UNIT and WEIGHT. Use the [workflow test](../tests/test_store_single_farm_approval.py) when changing allocation. |
| CSA membership purchases and selection | A membership is linked to a Core User and tracks quota and usage history. CSA rounds and Store share inventory sources and quota. See the tests for [membership purchases](../tests/test_csa_purchase_api.py) and [selection rounds](../tests/test_csa_rounds.py). |

The [admin order detail endpoint](../commerce/store_views.py) includes `buyer_user_id` (`null` for guests). CMS requests `?prefill=1` on that endpoint to load a duplicate's source data without reconciling the source order's expiry or reservations.

For idempotent writes, test the initial request, a retry with the same key, and a conflicting payload. Test on MySQL when changing row locks, lock ordering, or migration rollback. The Backend runbook in the workspace repository defines the release procedure and requirements.
