from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission


class MembershipSelfScopeDenied(PermissionDenied):
    default_code = "insufficient_scope"


class HasMembershipSelfScopes(BasePermission):
    def has_permission(self, request, view):
        token = request.auth
        if not (
            request.user
            and request.user.is_authenticated
            and request.user.can_access_core()
            and token
        ):
            return False
        if not {"profile", "email"}.issubset(set(token.scope.split())):
            raise MembershipSelfScopeDenied()
        return True
