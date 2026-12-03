from identity.navigation import (
    core_login_url,
    password_reset_url,
    public_site_url,
)
from identity.passwords import can_reset_password


def account_navigation(request):
    context = {
        "core_login_url": core_login_url(request),
        "password_reset_url": password_reset_url(request),
        "public_site_url": public_site_url(request),
    }
    match = request.resolver_match
    if match and match.url_name == "account_change_password" and request.user.is_authenticated:
        context["password_recovery_eligible"] = can_reset_password(request.user)
    return context
