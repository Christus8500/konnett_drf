import django_filters

from apps.jobs.models import JobDispute, JobRequest


class JobFilter(django_filters.FilterSet):
    class Meta:
        model = JobRequest
        fields = {
            "category__name": ["iexact", "icontains"],
            "primary_location__city": ["iexact"],
            "primary_location__state": ["iexact"],
            "primary_location__latitude": ["exact"],
            "primary_location__longitude": ["exact"],
            "secondary_location__city": ["iexact"],
            "secondary_location__state": ["iexact"],
            "secondary_location__latitude": ["exact"],
            "secondary_location__longitude": ["exact"],
            "status": ["iexact"],
            "points_amount": ["exact", "lt", "gt", "range"],
        }


class JobDisputeFilter(django_filters.FilterSet):
    is_resolved = django_filters.BooleanFilter(
        method="filter_is_resolved",
        help_text="true = an admin has decided; false = still open.",
    )
    provider_responded = django_filters.BooleanFilter(
        method="filter_provider_responded",
        help_text="true = the provider has responded; false = no response yet.",
    )
    job = django_filters.UUIDFilter(field_name="job_id", help_text="Job id.")
    created_after = django_filters.IsoDateTimeFilter(
        field_name="created_at", lookup_expr="gte"
    )
    created_before = django_filters.IsoDateTimeFilter(
        field_name="created_at", lookup_expr="lte"
    )

    class Meta:
        model = JobDispute
        fields = {
            "source": ["exact"],
            "decision": ["exact"],
        }

    def filter_is_resolved(self, queryset, name, value):
        # decision is stored as "" while unresolved.
        return queryset.exclude(decision="") if value else queryset.filter(decision="")

    def filter_provider_responded(self, queryset, name, value):
        return (
            queryset.exclude(provider_response="")
            if value
            else queryset.filter(provider_response="")
        )