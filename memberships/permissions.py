from rest_framework.permissions import BasePermission


class HasMembershipSelfScopes(BasePermission):
    def has_permission(self, request, view):
        token = request.auth
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.can_access_core()
            and token
            and {"profile", "email"}.issubset(set(token.scope.split()))
        )
