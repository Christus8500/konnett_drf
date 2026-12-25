"""
NEW FILE: apps/accounts/admin_actions.py
The two support actions, as a mixin for UserAdmin.
"""
import logging

from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.template.response import TemplateResponse

from apps.accounts.deletion import (
    DeletionBlocked,
    RestoreNotPossible,
    build_deletion_preview,
    request_account_deletion,
    restore_account_by_support,
)

logger = logging.getLogger(__name__)


class AccountDeletionAdminMixin:
    @admin.action(
        description="Start account deletion (30-day grace period)",
        permissions=["change"],
    )
    def schedule_account_deletion(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one account.", messages.ERROR)
            return None

        user = queryset.get()
        if user.is_staff:
            self.message_user(
                request, "Admin accounts cannot be deleted here.", messages.ERROR
            )
            return None
        if not user.is_active:
            self.message_user(
                request,
                "This account is already inactive (deletion may already be scheduled).",
                messages.ERROR,
            )
            return None

        # Second step: the confirmation page posted back with "apply".
        if "apply" in request.POST:
            try:
                scheduled_for = request_account_deletion(user)
            except DeletionBlocked as exc:
                self.message_user(
                    request,
                    "Cannot delete yet: " + " ".join(b["message"] for b in exc.blockers),
                    messages.ERROR,
                )
                return None
            logger.info(
                "Account deletion started by support admin_id=%s user_id=%s",
                request.user.pk,
                user.pk,
            )
            self.message_user(
                request,
                f"Deletion scheduled for {scheduled_for:%d %b %Y, %H:%M} UTC. "
                f"{user.email} has been emailed and can restore it until then.",
                messages.SUCCESS,
            )
            return None

        # First step: show what will happen and ask for confirmation.
        context = {
            **self.admin_site.each_context(request),
            "title": "Start account deletion",
            "user_obj": user,
            "preview": build_deletion_preview(user),
            "opts": self.model._meta,
            "queryset": queryset,
            "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(
            request, "admin/accounts/schedule_deletion.html", context
        )

    @admin.action(
        description="Restore account scheduled for deletion",
        permissions=["change"],
    )
    def restore_scheduled_deletion(self, request, queryset):
        restored, skipped = 0, 0
        for user in queryset:
            try:
                restore_account_by_support(user, acted_by=request.user)
                restored += 1
            except RestoreNotPossible:
                skipped += 1
        if restored:
            self.message_user(
                request,
                f"Restored {restored} account(s). Jobs that were cancelled and "
                "offers that were withdrawn stay that way.",
                messages.SUCCESS,
            )
        if skipped:
            self.message_user(
                request,
                f"{skipped} account(s) could not be restored (not scheduled for "
                "deletion, grace period over, or already deleted).",
                messages.WARNING,
            )
