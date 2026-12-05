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
| Order creation from CMS | `kind=new\|historical`. New orders follow the current checkout flow and deadlines. Historical orders record outcomes that already occurred. The [service](../commerce/admin_store_orders.py) and [tests](../tests/test_admin_store_order_creation.py) cover quotes, receipts, and recovery when the result is unknown. |
| Inventory and fulfillment | Farm owns supply. Store reserves stock and records inventory movements by source when approving an order or returning stock. The catalog supports UNIT and WEIGHT. Use the [workflow test](../tests/test_store_single_farm_approval.py) when changing allocation. |
| CSA membership purchases and selection | A membership is linked to a Core User and tracks quota and usage history. CSA rounds and Store share inventory sources and quota. See the tests for [membership purchases](../tests/test_csa_purchase_api.py) and [selection rounds](../tests/test_csa_rounds.py). |

For idempotent writes, test the initial request, a retry with the same key, and a conflicting payload. Test on MySQL when changing row locks, lock ordering, or migration rollback. The Backend runbook in the workspace repository defines the release procedure and requirements.
