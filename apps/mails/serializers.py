from rest_framework import serializers

from apps.mails.models import MailboxMessage

KIND_HELP = (
    "What the message is about. Decides which screen the app opens: "
    "`job`, `dispute`, `withdrawal`, `purchase`, `verification`, `account` or "
    "`other`."
)
OBJECT_ID_HELP = (
    "What to open, by kind. `job`: the job id (a provider opens "
    "`/jobs/provider/my-jobs/{id}/` if they were accepted for it, otherwise "
    "`/jobs/{id}/`; a cancelled job can return 404). `dispute`: the dispute id. "
    "`withdrawal`: the withdrawal id. `purchase`: the payment reference. "
    "Empty for `verification`, `account` and `other`."
)


class MailboxMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = MailboxMessage
        fields = [
            "id",
            "subject",
            "body",
            "kind",
            "object_id",
            "is_read",
            "read_at",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "kind",
            "object_id",
            "is_read",
            "read_at",
            "created_at",
        ]
        extra_kwargs = {
            "kind": {"help_text": KIND_HELP},
            "object_id": {"help_text": OBJECT_ID_HELP},
        }


class MailboxMessageListSerializer(serializers.ModelSerializer):
    class Meta:
        model = MailboxMessage
        fields = [
            "id",
            "subject",
            "kind",
            "object_id",
            "is_read",
            "created_at",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "kind": {"help_text": KIND_HELP},
            "object_id": {"help_text": OBJECT_ID_HELP},
        }


class MailboxUnreadCountSerializer(serializers.Serializer):
    # Documentation only.
    count = serializers.IntegerField(help_text="Number of unread messages.")


class MailboxMarkAllReadSerializer(serializers.Serializer):
    # Documentation only.
    updated = serializers.IntegerField(
        help_text="How many messages were marked as read."
    )
