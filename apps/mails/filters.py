import django_filters

from apps.core.choices import MailboxKind
from apps.mails.models import MailboxMessage


class MailboxMessageFilter(django_filters.FilterSet):
    kind = django_filters.ChoiceFilter(
        choices=MailboxKind.choices,
        help_text="Only messages of this kind.",
    )
    is_read = django_filters.BooleanFilter(
        help_text="true = read messages only, false = unread only.",
    )

    class Meta:
        model = MailboxMessage
        fields = ["kind", "is_read"]
