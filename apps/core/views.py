from datetime import date

from django.conf import settings
from django.urls import reverse
from django.views.generic import TemplateView

from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from drf_spectacular.utils import extend_schema

from apps.core.constants import (
    ACCOUNT_DELETION_GRACE_DAYS,
    ADMIN_FEE_RATE_PERCENT,
    JOB_REVIEW_WINDOW_HOURS,
    MAX_JOB_COMPLETION_IMAGES,
    MAX_JOB_PROGRESS_UPDATES,
    MAX_JOB_REQUEST_IMAGES,
    MINIMUM_JOB_POINTS,
    MINIMUM_PURCHASE_AMOUNT,
    MINIMUM_WITHDRAW_POINTS,
    NAIRA_PER_POINT,
)
from apps.core.utils import THROTTLED

# Create your views here.


def _n(value):
    return f"{value:,}"


def _effective_date():
    try:
        d = date.fromisoformat(settings.TERMS_VERSION)
    except ValueError:
        return settings.TERMS_VERSION
    return f"{d.day} {d:%B %Y}"


def _absolute(name):
    # EMAIL_LINK_BASE_URL is the public https address of this server.
    return settings.EMAIL_LINK_BASE_URL.rstrip("/") + reverse(name)


def legal_context():
    """Single source for the numbers in the pages and in the config endpoint."""
    return {
        "app_name": "Konnett",
        "company_name": settings.LEGAL_COMPANY_NAME,
        "legal_address": settings.LEGAL_ADDRESS,
        "support_email": settings.SUPPORT_EMAIL,
        "terms_version": settings.TERMS_VERSION,
        "effective_date": _effective_date(),
        "fee_percent": ADMIN_FEE_RATE_PERCENT,
        "credited_percent": 100 - ADMIN_FEE_RATE_PERCENT,
        "naira_per_point": NAIRA_PER_POINT,
        "min_purchase": _n(MINIMUM_PURCHASE_AMOUNT),
        "min_withdraw": _n(MINIMUM_WITHDRAW_POINTS),
        "min_job_points": _n(MINIMUM_JOB_POINTS),
        "review_hours": JOB_REVIEW_WINDOW_HOURS,
        "grace_days": ACCOUNT_DELETION_GRACE_DAYS,
        "terms_url": _absolute("legal-terms"),
        "privacy_url": _absolute("legal-privacy"),
        "delete_account_url": _absolute("legal-delete-account"),
    }


class LegalPageView(TemplateView):
    page = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(legal_context())
        context["page"] = self.page
        return context


class ConfigPointsSerializer(serializers.Serializer):
    naira_per_point = serializers.IntegerField()
    minimum_job_points = serializers.IntegerField()
    minimum_purchase_amount = serializers.IntegerField(help_text="In naira.")
    minimum_withdrawal_points = serializers.IntegerField()
    platform_fee_percent = serializers.IntegerField(
        help_text=(
            "Taken from the points a customer buys (they receive the rest) and "
            "from the points a provider is paid for a job."
        )
    )


class ConfigLimitsSerializer(serializers.Serializer):
    max_job_images = serializers.IntegerField()
    max_completion_images = serializers.IntegerField()
    max_progress_updates = serializers.IntegerField()


class ConfigJobsSerializer(serializers.Serializer):
    review_window_hours = serializers.IntegerField(
        help_text="Customer review time after a completion request."
    )


class ConfigAccountsSerializer(serializers.Serializer):
    deletion_grace_days = serializers.IntegerField()


class ConfigLegalSerializer(serializers.Serializer):
    terms_version = serializers.CharField()
    terms_url = serializers.URLField()
    privacy_url = serializers.URLField()
    delete_account_url = serializers.URLField()
    support_email = serializers.CharField(allow_blank=True)


class ConfigAppSerializer(serializers.Serializer):
    min_supported_version = serializers.CharField(
        help_text="App versions below this must update before continuing."
    )
    latest_version = serializers.CharField()
    android_store_url = serializers.CharField(allow_null=True)
    ios_store_url = serializers.CharField(allow_null=True)


class ConfigPaymentsSerializer(serializers.Serializer):
    currency = serializers.CharField()
    flutterwave_public_key = serializers.CharField(
        allow_null=True, help_text="A public key, safe for the app."
    )


class AppConfigSerializer(serializers.Serializer):
    points = ConfigPointsSerializer()
    limits = ConfigLimitsSerializer()
    jobs = ConfigJobsSerializer()
    accounts = ConfigAccountsSerializer()
    legal = ConfigLegalSerializer()
    app = ConfigAppSerializer()
    payments = ConfigPaymentsSerializer()


def build_app_config():
    ctx = legal_context()
    return {
        "points": {
            "naira_per_point": NAIRA_PER_POINT,
            "minimum_job_points": MINIMUM_JOB_POINTS,
            "minimum_purchase_amount": MINIMUM_PURCHASE_AMOUNT,
            "minimum_withdrawal_points": MINIMUM_WITHDRAW_POINTS,
            "platform_fee_percent": ADMIN_FEE_RATE_PERCENT,
        },
        "limits": {
            "max_job_images": MAX_JOB_REQUEST_IMAGES,
            "max_completion_images": MAX_JOB_COMPLETION_IMAGES,
            "max_progress_updates": MAX_JOB_PROGRESS_UPDATES,
        },
        "jobs": {"review_window_hours": JOB_REVIEW_WINDOW_HOURS},
        "accounts": {"deletion_grace_days": ACCOUNT_DELETION_GRACE_DAYS},
        "legal": {
            "terms_version": ctx["terms_version"],
            "terms_url": ctx["terms_url"],
            "privacy_url": ctx["privacy_url"],
            "delete_account_url": ctx["delete_account_url"],
            "support_email": ctx["support_email"] or "",
        },
        "app": {
            "min_supported_version": settings.APP_MIN_SUPPORTED_VERSION,
            "latest_version": settings.APP_LATEST_VERSION,
            "android_store_url": settings.ANDROID_STORE_URL or None,
            "ios_store_url": settings.IOS_STORE_URL or None,
        },
        "payments": {
            "currency": settings.PAYMENT_CURRENCY,
            "flutterwave_public_key": getattr(settings, "FLUTTERWAVE_PUBLIC_KEY", "")
            or None,
        },
    }


@extend_schema(
    tags=["Config"],
    summary="App configuration",
    description=(
        "Public, no login needed. Call it when the app starts, and before "
        "registration to get the terms and privacy links. Holds the limits and "
        "fees the app should show (so they are never hard-coded), the current "
        "terms version, the minimum supported app version for a forced update, "
        "and the public payment key. May be cached for 5 minutes."
    ),
    responses={200: AppConfigSerializer, 429: THROTTLED},
)
class AppConfigView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    http_method_names = ["get"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "config"

    def get(self, request):
        response = Response(AppConfigSerializer(build_app_config()).data)
        response["Cache-Control"] = "public, max-age=300"
        return response
