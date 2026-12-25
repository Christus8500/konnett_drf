"""
REPLACES apps/accounts/admin.py
Your existing UserAdmin, plus the two support actions and read-only fields for
the new deletion and terms data (so nobody edits them by hand).
"""
from django.contrib import admin

from apps.accounts.admin_actions import AccountDeletionAdminMixin
from apps.accounts.models import User


# Register your models here.
@admin.register(User)
class UserAdmin(AccountDeletionAdminMixin, admin.ModelAdmin):
    list_display = ("email", "role", "is_active", "deletion_scheduled_for")
    list_filter = ("role", "is_active")
    search_fields = ("email", "phone_number")
    readonly_fields = (
        "email",
        "phone_number",
        "first_name",
        "last_name",
        "deletion_requested_at",
        "deletion_scheduled_for",
        "deletion_reminder_sent_at",
        "anonymized_at",
        "terms_version",
        "terms_accepted_at",
    )
    actions = ["schedule_account_deletion", "restore_scheduled_deletion"]