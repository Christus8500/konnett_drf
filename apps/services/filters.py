import django_filters
from apps.services.models import Service


# Filter class for the Service model, allowing filtering by category and active status.
class ServiceFilter(django_filters.FilterSet):
    category = django_filters.UUIDFilter(
        field_name="category_id", help_text="Category id."
    )
    provider = django_filters.UUIDFilter(
        field_name="provider_id", help_text="Provider profile id."
    )
    min_rating = django_filters.NumberFilter(
        field_name="provider__average_rating",
        lookup_expr="gte",
        help_text="Only services of providers rated at least this (0 to 5).",
    )

    class Meta:
        model = Service
        fields = ["category__name", "is_active"]
