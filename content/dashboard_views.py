from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from commerce.serializers import StrictSerializer
from content.dashboard import build_admin_dashboard
from content.permissions import IsWebsiteAdmin
from content.views import admin_no_store


class DashboardQuerySerializer(StrictSerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")


class AdminDashboardView(APIView):
    permission_classes = [IsWebsiteAdmin]
    http_method_names = ["get"]

    def finalize_response(self, request, response, *args, **kwargs):
        return admin_no_store(super().finalize_response(request, response, *args, **kwargs))

    def get(self, request):
        if len(request.query_params.getlist("locale")) > 1:
            raise serializers.ValidationError({"locale": "Provide this parameter once."})
        query = DashboardQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        return Response({"data": build_admin_dashboard(now=timezone.now(), **query.validated_data)})
