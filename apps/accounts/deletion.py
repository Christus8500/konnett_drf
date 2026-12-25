"""

All the deletion logic lives here so the views and tasks stay thin.

Flow
  preview  -> build_deletion_preview(user)        (what the app shows)
  request  -> request_account_deletion(user)      (deactivate, 30 days)
  restore  -> restore_account(email, password)    (within the 30 days)
  day 30   -> anonymize_account(user_id)          (Celery, daily)

"""

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from apps.core.choices import (
    JobOfferStatus,
    JobRequestStatus,
    PaymentStatus,
    TransactionType,
    WithdrawalStatus,
)
from apps.core.constants import (
    ACCOUNT_DELETION_GRACE_DAYS,
    ACCOUNT_DELETION_REMINDER_DAYS,
    MINIMUM_WITHDRAW_POINTS,
    PENDING_PURCHASE_WINDOW_HOURS,
)
from apps.core.models import Address

from apps.accounts.tokens import blacklist_all_tokens

from apps.jobs.models import JobRequest, JobRequestOffer
from apps.jobs.services import cancel_job_request

from apps.konnett_points.models import (
    PointPurchase,
    PointWallet,
    WithdrawalRequest,
)
from apps.konnett_points.utils import create_point_transaction

from apps.mails.models import EmailOutbox, MailboxMessage
from apps.mails.services import queue_email
from apps.mails.tasks import process_email_outbox

from apps.providers.models import ProviderVerification

from apps.services.models import Service

logger = logging.getLogger(__name__)
User = get_user_model()

ACTIVE_JOB_STATUSES = [
    JobRequestStatus.IN_PROGRESS,
    JobRequestStatus.AWAITING_CONFIRMATION,
    JobRequestStatus.DISPUTED,
]


class DeletionBlocked(Exception):
    """Raised when something stops the account from being deleted right now."""

    def __init__(self, blockers):
        super().__init__("Account deletion is blocked.")
        self.blockers = blockers


class RestoreNotPossible(Exception):
    """Wrong credentials, or the account can't be restored. Deliberately vague."""


def _profiles(user):
    # A missing reverse OneToOne raises an AttributeError subclass, so the
    # getattr default covers it.
    return (
        getattr(user, "customer_profile", None),
        getattr(user, "provider_profile", None),
    )


def _plural(n, singular, plural=None):
    return singular if n == 1 else (plural or f"{singular}s")


def _queue_email_after_commit(*, key, recipient, email_type, payload):
    email, _ = queue_email(
        idempotency_key=key,
        recipient=recipient,
        email_type=email_type,
        payload=payload,
    )
    transaction.on_commit(
        lambda eid=email.pk: process_email_outbox.delay(eid), robust=True
    )


# ---------------------------------------------------------------------------
# Blockers and preview
# ---------------------------------------------------------------------------
def get_deletion_blockers(user):
    customer, provider = _profiles(user)
    blockers = []

    active = 0
    if customer:
        active += JobRequest.objects.filter(
            customer=customer, status__in=ACTIVE_JOB_STATUSES
        ).count()
    if provider:
        active += JobRequest.objects.filter(
            job_offers__provider=provider,
            job_offers__status=JobOfferStatus.ACCEPTED,
            status__in=ACTIVE_JOB_STATUSES,
        ).count()
    if active:
        blockers.append(
            {
                "code": "active_jobs",
                "message": (
                    f"You have {active} {_plural(active, 'job')} in progress, "
                    "awaiting confirmation or in dispute. Finish "
                    f"{'it' if active == 1 else 'them'} before deleting your account."
                ),
            }
        )

    if WithdrawalRequest.objects.filter(
        user=user, status=WithdrawalStatus.PENDING
    ).exists():
        blockers.append(
            {
                "code": "pending_withdrawal",
                "message": (
                    "You have a withdrawal request that is still pending. "
                    "Cancel it from your withdrawals, or wait until it has "
                    "been processed, before deleting your account."
                ),
            }
        )
    if WithdrawalRequest.objects.filter(
        user=user, status=WithdrawalStatus.APPROVED
    ).exists():
        blockers.append(
            {
                "code": "approved_withdrawal",
                "message": (
                    "You have an approved withdrawal that has not been paid "
                    "yet. Wait until it is paid before deleting your account."
                ),
            }
        )

    return blockers


def build_deletion_preview(user):
    """Everything the app needs for the warning screen, worded server-side."""
    now = timezone.now()
    customer, provider = _profiles(user)
    grace = ACCOUNT_DELETION_GRACE_DAYS

    wallet = PointWallet.objects.filter(user=user).first()
    available = wallet.available_points if wallet else 0
    locked = wallet.locked_points if wallet else 0
    forfeited = available + locked

    jobs_to_cancel = (
        JobRequest.objects.filter(
            customer=customer,
            status__in=[JobRequestStatus.PENDING, JobRequestStatus.OPEN],
        ).count()
        if customer
        else 0
    )
    offers_to_withdraw = (
        JobRequestOffer.objects.filter(
            provider=provider,
            status=JobOfferStatus.PENDING,
            job__status=JobRequestStatus.OPEN,
        ).count()
        if provider
        else 0
    )
    pending_purchases = (
        PointPurchase.objects.filter(
            customer=customer,
            status=PaymentStatus.PENDING,
            created_at__gte=now - timedelta(hours=PENDING_PURCHASE_WINDOW_HOURS),
        ).count()
        if customer
        else 0
    )
    has_services = (
        Service.objects.filter(provider=provider).exists() if provider else False
    )

    blockers = get_deletion_blockers(user)
    can_withdraw_first = available >= MINIMUM_WITHDRAW_POINTS
    acknowledgement_required = forfeited > 0 or pending_purchases > 0

    warnings = [
        f"Your account will be deactivated now and permanently deleted after "
        f"{grace} days. You can restore it at any time during those {grace} days "
        "by signing in again from the app.",
    ]
    if forfeited > 0:
        text = (
            f"Your wallet balance of {forfeited:,} points will be permanently "
            "forfeited when the account is deleted."
        )
        if can_withdraw_first:
            text += " Withdraw your available points first if you want to keep them."
        elif available > 0:
            text += (
                f" The minimum withdrawal is {MINIMUM_WITHDRAW_POINTS:,} points, "
                "so a smaller balance cannot be withdrawn."
            )
        warnings.append(text)
    if pending_purchases:
        warnings.append(
            f"{pending_purchases} {_plural(pending_purchases, 'payment')} "
            f"{'is' if pending_purchases == 1 else 'are'} still being processed. "
            "If successful, the points will be credited to your wallet and "
            "forfeited with the rest, unless you restore your account."
        )
    if jobs_to_cancel:
        warnings.append(
            f"{jobs_to_cancel} of your pending or open "
            f"{_plural(jobs_to_cancel, 'job')} will be cancelled and any offers "
            "rejected. This cannot be undone, even if you restore your account."
        )
    if offers_to_withdraw:
        warnings.append(
            f"{offers_to_withdraw} of your pending "
            f"{_plural(offers_to_withdraw, 'offer')} will be withdrawn. This cannot "
            "be undone, even if you restore your account."
        )
    if has_services:
        warnings.append(
            "Your services will be hidden from the marketplace and deleted "
            "when the account is deleted."
        )
    warnings.append("You will be signed out on all devices.")

    will_be_deleted = [
        "Your name, email address and phone number",
        "Your profile photo and saved address",
        "Your bank details",
        "Your inbox messages",
        "The street address and coordinates on your job locations",
    ]
    if provider:
        will_be_deleted += [
            "Your services",
            "Your verification documents and selfie",
        ]
    will_be_kept = [
        "Job, payment and withdrawal records, without your personal details, "
        "for financial and dispute purposes",
        "Ratings you gave or received, shown as 'Deleted User'",
    ]

    return {
        "can_delete": not blockers,
        "blockers": blockers,
        "grace_days": grace,
        "scheduled_for": now + timedelta(days=grace),
        "wallet": {
            "available_points": available,
            "locked_points": locked,
            "forfeited_points": forfeited,
            "minimum_withdrawal_points": MINIMUM_WITHDRAW_POINTS,
            "can_withdraw_first": can_withdraw_first,
        },
        "pending_purchases": pending_purchases,
        "jobs_to_cancel": jobs_to_cancel,
        "offers_to_withdraw": offers_to_withdraw,
        "acknowledgement_required": acknowledgement_required,
        "warnings": warnings,
        "will_be_deleted": will_be_deleted,
        "will_be_kept": will_be_kept,
    }


# ---------------------------------------------------------------------------
# Request deletion (starts the grace period)
# ---------------------------------------------------------------------------
def request_account_deletion(user):
    """Returns the datetime when the deletion becomes final."""
    customer, provider = _profiles(user)

    blockers = get_deletion_blockers(user)
    if blockers:
        raise DeletionBlocked(blockers)

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if locked_user.deletion_scheduled_for:  # double submit
            return locked_user.deletion_scheduled_for

        # 1. Cancel the customer's pending/open jobs (same code as the
        #    "cancel job" endpoint: releases points, rejects offers).
        if customer:
            job_ids = list(
                JobRequest.objects.filter(
                    customer=customer,
                    status__in=[JobRequestStatus.PENDING, JobRequestStatus.OPEN],
                ).values_list("pk", flat=True)
            )
            for job_id in job_ids:
                job = (
                    JobRequest.objects.select_for_update(of=("self",))
                    .select_related("customer__user")
                    .get(pk=job_id)
                )
                if job.status in (JobRequestStatus.PENDING, JobRequestStatus.OPEN):
                    cancel_job_request(job)

        # 2. Withdraw the provider's pending offers. Lock order everywhere:
        #    job first, then offer. The post_save signal moves a job back to
        #    PENDING when its last pending offer is withdrawn.
        if provider:
            pairs = list(
                JobRequestOffer.objects.filter(
                    provider=provider, status=JobOfferStatus.PENDING
                ).values_list("pk", "job_id")
            )
            for offer_id, job_id in pairs:
                job = JobRequest.objects.select_for_update(of=("self",)).get(pk=job_id)
                offer = JobRequestOffer.objects.select_for_update(of=("self",)).get(
                    pk=offer_id
                )
                if (
                    offer.status == JobOfferStatus.PENDING
                    and job.status == JobRequestStatus.OPEN
                ):
                    offer.status = JobOfferStatus.WITHDRAWN
                    offer.save(update_fields=["status", "updated_at"])

        # 3. Re-check now that everything is locked. Anything that slipped in
        #    (for example an offer accepted a moment ago) rolls it all back.
        blockers = get_deletion_blockers(locked_user)
        if blockers:
            raise DeletionBlocked(blockers)

        # 4. Deactivate and schedule.
        now = timezone.now()
        scheduled_for = now + timedelta(days=ACCOUNT_DELETION_GRACE_DAYS)
        locked_user.is_active = False
        locked_user.deletion_requested_at = now
        locked_user.deletion_scheduled_for = scheduled_for
        locked_user.deletion_reminder_sent_at = None
        locked_user.save(
            update_fields=[
                "is_active",
                "deletion_requested_at",
                "deletion_scheduled_for",
                "deletion_reminder_sent_at",
                "updated_at",
            ]
        )

        # 5. Revoke every refresh token (access tokens stop working because
        #    inactive users are rejected on every request).
        blacklist_all_tokens(user=locked_user)

        # 6. Confirmation email.
        _queue_email_after_commit(
            key=f"account-deletion-scheduled:{locked_user.pk}:{int(scheduled_for.timestamp())}",
            recipient=locked_user.email,
            email_type="account_deletion_scheduled",
            payload={"user_id": str(locked_user.pk)},
        )

    logger.info(
        "Account deletion requested user_id=%s scheduled_for=%s",
        user.pk,
        scheduled_for.isoformat(),
    )
    return scheduled_for


# ---------------------------------------------------------------------------
# Restore (inside the grace period)
# ---------------------------------------------------------------------------
def _restore_user(user_pk):
    """Shared by both restores. Raises RestoreNotPossible if not restorable."""
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user_pk)
        now = timezone.now()
        if (
            user.is_active
            or user.is_staff
            or user.anonymized_at is not None
            or user.deletion_scheduled_for is None
            or user.deletion_scheduled_for <= now
        ):
            raise RestoreNotPossible

        user.is_active = True
        user.deletion_requested_at = None
        user.deletion_scheduled_for = None
        user.deletion_reminder_sent_at = None
        user.save(
            update_fields=[
                "is_active",
                "deletion_requested_at",
                "deletion_scheduled_for",
                "deletion_reminder_sent_at",
                "updated_at",
            ]
        )

        _queue_email_after_commit(
            key=f"account-restored:{user.pk}:{int(now.timestamp())}",
            recipient=user.email,
            email_type="account_restored",
            payload={"user_id": str(user.pk)},
        )
    return user


def restore_account(email, password):
    user = User.objects.filter(email__iexact=email.strip()).first()
    if user is None or not user.check_password(password):
        raise RestoreNotPossible
    user = _restore_user(user.pk)
    logger.info("Account restored user_id=%s", user.pk)


def restore_account_by_support(user, acted_by=None):
    """No password. Used by the admin action and the management command."""
    restored = _restore_user(user.pk)
    logger.info(
        "Account restored by support user_id=%s acted_by=%s",
        restored.pk,
        getattr(acted_by, "pk", None),
    )
    return restored


# ---------------------------------------------------------------------------
# Day 30: anonymize
# ---------------------------------------------------------------------------
def _remove_address(address_id):
    """Delete a profile address, or scrub it if a job still points at it."""
    if not address_id:
        return
    unreferenced = Address.objects.filter(
        pk=address_id, primary_jobs__isnull=True, secondary_jobs__isnull=True
    )
    if unreferenced.exists():
        unreferenced.delete()
    else:
        Address.objects.filter(pk=address_id).update(
            address="", latitude=None, longitude=None
        )


def anonymize_account(user_id):
    """
    Permanently erase the account's personal data and forfeit its wallet.
    Returns True when the account was anonymized, False when it was skipped.
    Jobs, offers, ratings, disputes, purchases, withdrawals and transactions
    are kept (they are PROTECTed and are financial records), without any
    personal details attached.
    """
    files_to_delete = []

    def detach_file(instance, attr):
        # Clear the DB reference now; delete the stored file after commit.
        f = getattr(instance, attr)
        if f and f.name:
            files_to_delete.append((f.storage, f.name))
        setattr(instance, attr, "")

    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=user_id).first()
        now = timezone.now()
        if (
            user is None
            or user.is_active
            or user.is_staff
            or user.anonymized_at is not None
            or user.deletion_scheduled_for is None
            or user.deletion_scheduled_for > now
        ):
            return False

        # Safety checks BEFORE changing anything.
        blockers = get_deletion_blockers(user)
        if blockers:
            logger.error(
                "Account purge skipped, blockers present user_id=%s blockers=%s",
                user.pk,
                [b["code"] for b in blockers],
            )
            return False

        wallet = PointWallet.objects.select_for_update().filter(user=user).first()
        if wallet and wallet.locked_points > 0:
            logger.error(
                "Account purge skipped, locked points remain user_id=%s locked=%s",
                user.pk,
                wallet.locked_points,
            )
            return False

        customer, provider = _profiles(user)
        old_email = user.email

        # 1. Forfeit the wallet balance.
        forfeited = 0
        if wallet and wallet.available_points > 0:
            forfeited = wallet.available_points
            create_point_transaction(
                wallet=wallet,
                points=-forfeited,
                transaction_type=TransactionType.ADJUSTMENT,
            )
            wallet.available_points = 0
            wallet.save(update_fields=["available_points", "updated_at"])

        # 2. Customer data.
        if customer:
            address_id = customer.address_id
            detach_file(customer, "profile_image")
            customer.address = None
            customer.save(update_fields=["profile_image", "address", "updated_at"])
            _remove_address(address_id)

            # The customer's job locations hold real street addresses.
            Address.objects.filter(
                Q(primary_jobs__customer=customer)
                | Q(secondary_jobs__customer=customer)
            ).update(address="", latitude=None, longitude=None)

        # 3. Provider data.
        if provider:
            address_id = provider.address_id
            detach_file(provider, "profile_image")
            provider.address = None
            provider.business_name = "Deleted provider"
            provider.bio = ""
            provider.is_available = False
            provider.save(
                update_fields=[
                    "profile_image",
                    "address",
                    "business_name",
                    "bio",
                    "is_available",
                    "updated_at",
                ]
            )
            _remove_address(address_id)

            verification = ProviderVerification.objects.filter(
                provider=provider
            ).first()
            if verification:
                detach_file(verification, "id_document")
                detach_file(verification, "selfie_image")
                verification.admin_comment = ""
                verification.save(
                    update_fields=[
                        "id_document",
                        "selfie_image",
                        "admin_comment",
                        "updated_at",
                    ]
                )

            Service.objects.filter(provider=provider).delete()

        # 4. Inbox, bank snapshots on old withdrawals, queued emails.
        MailboxMessage.objects.filter(user=user).delete()
        WithdrawalRequest.objects.filter(user=user).update(
            account_number="", account_name="", bank_name=""
        )
        EmailOutbox.objects.filter(recipient__iexact=old_email).delete()  # ADJUST field

        # 5. The user row itself.
        user.first_name = "Deleted"
        user.last_name = "User"
        user.email = f"deleted-{user.pk}@deleted.invalid"
        user.phone_number = ""
        user.account_number = ""
        user.account_name = ""
        user.bank_name = ""
        user.bank_details_changed_at = None
        user.email_verified = False
        user.set_unusable_password()
        user.anonymized_at = now
        user.save(
            update_fields=[
                "first_name",
                "last_name",
                "email",
                "phone_number",
                "account_number",
                "account_name",
                "bank_name",
                "bank_details_changed_at",
                "email_verified",
                "password",
                "anonymized_at",
                "updated_at",
            ]
        )

        for storage, name in files_to_delete:
            transaction.on_commit(lambda s=storage, n=name: s.delete(n), robust=True)

    logger.info(
        "Account anonymized user_id=%s forfeited_points=%s files=%s",
        user_id,
        forfeited,
        len(files_to_delete),
    )
    return True


# ---------------------------------------------------------------------------
# Reminder before the end of the grace period
# ---------------------------------------------------------------------------
def queue_due_reminders():
    now = timezone.now()
    horizon = now + timedelta(days=ACCOUNT_DELETION_REMINDER_DAYS)
    users = User.objects.filter(
        is_active=False,
        anonymized_at__isnull=True,
        deletion_scheduled_for__gt=now,
        deletion_scheduled_for__lte=horizon,
        deletion_reminder_sent_at__isnull=True,
    )
    queued = 0
    for user in users.iterator():
        with transaction.atomic():
            _queue_email_after_commit(
                key=f"account-deletion-reminder:{user.pk}:{int(user.deletion_scheduled_for.timestamp())}",
                recipient=user.email,
                email_type="account_deletion_reminder",
                payload={"user_id": str(user.pk)},
            )
            User.objects.filter(pk=user.pk).update(deletion_reminder_sent_at=now)
            queued += 1
    return queued
