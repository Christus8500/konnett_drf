import django_filters

from apps.konnett_points.models import PointTransaction, WithdrawalRequest
from apps.core.choices import TransactionType


class TransactionTypeInFilter(django_filters.BaseInFilter, django_filters.CharFilter):
    """Comma-separated list, e.g. ?transaction_type__in=purchase,refund"""
    

class PointTransactionFilter(django_filters.FilterSet):
    transaction_type = django_filters.ChoiceFilter(
        choices=TransactionType.choices,
        help_text=(
            "One transaction type: purchase, lock, unlock, provider_pay, earned, "
            "withdrawal, refund, adjustment or admin_fee."
        ),
    )
    transaction_type__in = TransactionTypeInFilter(
        field_name="transaction_type",
        lookup_expr="in",
        help_text="Several transaction types, comma-separated, e.g. `purchase,refund`.",
    )
    job = django_filters.UUIDFilter(field_name="job_id", help_text="Job id.")
    created_after = django_filters.IsoDateTimeFilter(
        field_name="created_at", lookup_expr="gte"
    )
    created_before = django_filters.IsoDateTimeFilter(
        field_name="created_at", lookup_expr="lte"
    )

    class Meta:
        model = PointTransaction
        fields = ["transaction_type"]


class WithdrawalRequestFilter(django_filters.FilterSet):
    class Meta:
        model = WithdrawalRequest
        fields = [
            "status",
        ]
