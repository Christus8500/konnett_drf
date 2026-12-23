from html import escape

from django.db import transaction

from apps.core.utils import send_email, mask_account_number
from apps.core.choices import MailboxKind, WithdrawalStatus
from apps.core.constants import ADMIN_FEE_RATE_PERCENT

from apps.mails.services import create_mailbox_message, queue_email


# Purchases point at the payment reference, because that is what
# GET /konnett_points/purchases/{payment_reference}/ takes.
def _purchase_target(purchase):
    return {"kind": MailboxKind.PURCHASE, "object_id": purchase.payment_reference}


def _withdrawal_target(withdrawal):
    return {"kind": MailboxKind.WITHDRAWAL, "object_id": withdrawal.pk}


def create_point_purchase_initiated_notification(user, purchase):
    return create_mailbox_message(
        user=user,
        subject="Point Purchase Initiated",
        body=(
            f"Hi {user.first_name},\n\n"
            f"Your purchase #{purchase.payment_reference} of {purchase.points} points has been initiated.\n\n"
            f"Please note that {ADMIN_FEE_RATE_PERCENT}% of the purchased points will be deducted as the administrative fee.\n\n"
            f"Administrative fee is {purchase.admin_fee_points}.\n\n"
            f"Your credited points is {purchase.credited_points}.\n\n"
            "Thanks."
        ),
        **_purchase_target(purchase),
    )


def create_point_purchase_failed_notification(user, purchase):
    return create_mailbox_message(
        user=user,
        subject="Point Purchase Failed",
        body=(
            f"Hi {user.first_name},\n\n"
            f"Your purchase #{purchase.payment_reference} of {purchase.points} points has failed.\n\n"
            "If the issue was not from your end, contact support. Don't try to retry the purchase.\n\n"
            "Thanks."
        ),
        **_purchase_target(purchase),
    )


def create_point_purchase_successful_notification(user, purchase):
    return create_mailbox_message(
        user=user,
        subject="Point Purchase Successful",
        body=(
            f"Hi {user.first_name},\n\n"
            f"Your purchase #{purchase.payment_reference} of {purchase.points} points has been successful.\n\n"
            f"Please note that {ADMIN_FEE_RATE_PERCENT}% of the purchased points will be deducted as the administrative fee.\n\n"
            f"Administrative fee is {purchase.admin_fee_points}.\n\n"
            f"Your credited points is {purchase.credited_points}.\n\n"
            "Thanks."
        ),
        **_purchase_target(purchase),
    )


def _bank_details_lines(withdrawal):
    # Always read the snapshot taken at request time, never the live User
    return [
        f"Account Number: {mask_account_number(withdrawal.account_number)}",
        f"Account Name: {withdrawal.account_name}",
        f"Bank Name: {withdrawal.bank_name}",
    ]


def create_withdrawal_request_received_notification(user, withdrawal):
    return create_mailbox_message(
        user=user,
        subject="Withdrawal Request Received",
        body=(
            f"Hi {user.first_name},\n\n"
            f"We have received your request #{withdrawal.withdrawal_reference} "
            f"to withdraw {withdrawal.points} points.\n\n"
            "Our team is reviewing the request, we will contact you on any updates.\n\n"
            "Payment will be made to:\n\n"
            + "\n".join(_bank_details_lines(withdrawal))
            + "\n\nIf these details are wrong, contact support before the "
            "request is approved.\n\nThanks."
        ),
        **_withdrawal_target(withdrawal),
    )


def create_withdrawal_status_notification(
    user, withdrawal, status, reject_reason=None
):
    """Inbox message for an approved, rejected or paid withdrawal (the emails
    for the same events are sent by send_withdrawal_email)."""
    reference = withdrawal.withdrawal_reference
    points = withdrawal.points
    bank_lines = "\n".join(_bank_details_lines(withdrawal))

    if status == WithdrawalStatus.APPROVED:
        subject = "Withdrawal Request Approved"
        body = (
            f"Hi {user.first_name},\n\n"
            f"Your withdrawal request #{reference} of {points} points was approved.\n\n"
            f"Payment will be made to:\n\n{bank_lines}\n\n"
            "We will let you know when the payment has been made.\n\n"
            "Thanks."
        )
    elif status == WithdrawalStatus.REJECTED:
        subject = "Withdrawal Request Rejected"
        body = (
            f"Hi {user.first_name},\n\n"
            f"Your withdrawal request #{reference} of {points} points was rejected.\n\n"
            f"Reason:\n{reject_reason or 'No reason was provided.'}\n\n"
            f"The {points} points have been returned to your available balance.\n\n"
            "Thanks."
        )
    elif status == WithdrawalStatus.PAID:
        subject = "Withdrawal Paid"
        body = (
            f"Hi {user.first_name},\n\n"
            f"Your withdrawal request #{reference} of {points} points has been paid.\n\n"
            f"Payment was made to:\n\n{bank_lines}\n\n"
            "Thanks."
        )
    else:
        raise ValueError(f"Unsupported withdrawal status: {status}")

    return create_mailbox_message(
        user=user,
        subject=subject,
        body=body,
        **_withdrawal_target(withdrawal),
    )


def send_point_purchase_email(user, purchase, *, successful: bool):
    status = "successful" if successful else "failed"

    first_name = user.first_name or "there"
    reference = str(purchase.payment_reference)
    points = str(purchase.points)

    text_content = (
        f"Hi {first_name},\n\n"
        f"Your purchase #{reference} of {points} points "
        f"{'was completed successfully.' if successful else 'has failed.'}\n\n"
    )

    html_content = (
        f"<p>Hi {escape(first_name)},</p>"
        f"<p>Your purchase #{escape(reference)} of "
        f"{escape(points)} points "
        f"{'was completed successfully.' if successful else 'has failed.'}</p>"
    )

    if successful:
        admin_fee = str(purchase.admin_fee_points)
        credited_points = str(purchase.credited_points)

        text_content += (
            f"Please note that {ADMIN_FEE_RATE_PERCENT}% of the purchased points "
            "will be deducted as the administrative fee.\n\n"
            f"Administrative fee: {admin_fee} points.\n\n"
            f"Points credited to your account: {credited_points}.\n\n"
        )

        html_content += (
            f"<p>Please note that {ADMIN_FEE_RATE_PERCENT}% of the purchased points "
            "will be deducted as the administrative fee.</p>"
            f"<p>Administrative fee: {escape(admin_fee)} points.</p>"
            f"<p>Points credited to your account: "
            f"{escape(credited_points)}.</p>"
        )
    else:
        text_content += (
            "If you believe this failure was an error, "
            "please contact support before attempting another purchase.\n\n"
        )

        html_content += (
            "<p>If you believe this failure was an error, "
            "please contact support before attempting another purchase.</p>"
        )

    text_content += "Thanks."
    html_content += "<p>Thanks.</p>"

    send_email(
        subject=f"Point Purchase {status.title()}",
        to=user.email,
        text_content=text_content,
        html_content=html_content,
    )


def send_point_purchase_failed_email(user, purchase):
    return send_point_purchase_email(user, purchase, successful=False)


def send_point_purchase_successful_email(user, purchase):
    return send_point_purchase_email(user, purchase, successful=True)


def send_withdrawal_email(user, withdrawal, status, reject_reason=None):
    first_name = user.first_name or "there"
    reference = str(withdrawal.withdrawal_reference)
    points = str(withdrawal.points)

    if status == WithdrawalStatus.APPROVED:
        subject = "Withdrawal Request Approved"
        lines = [
            f"Your withdrawal request #{reference} of {points} points "
            "was approved successfully.",
            "Your bank will be credited in time.",
            "Withdrawal Bank Details:",
            *_bank_details_lines(withdrawal),
        ]
    elif status == WithdrawalStatus.REJECTED:
        subject = "Withdrawal Request Rejected"
        lines = [
            f"Your withdrawal request #{reference} of {points} points was rejected.",
            "The reason is:",
            str(reject_reason) if reject_reason else "No reason was provided.",
        ]
    elif status == WithdrawalStatus.PAID:
        subject = "Withdrawal Request Processed"
        lines = [
            f"Your withdrawal request #{reference} of {points} points was successful.",
            "Payment has been made to your bank.",
            "Withdrawal Bank Details:",
            *_bank_details_lines(withdrawal),
        ]
    else:
        raise ValueError(f"Unsupported withdrawal status: {status}")

    text_content = f"Hi {first_name},\n\n" + "\n\n".join(lines)
    html_content = f"<p>Hi {escape(first_name)},</p>" + "".join(
        f"<p>{escape(line)}</p>" for line in lines
    )

    return send_email(
        subject=subject,
        to=user.email,
        text_content=text_content,
        html_content=html_content,
    )


def queue_withdrawal_email(withdrawal, status, reject_reason=None):
    from apps.mails.tasks import process_email_outbox  # avoids a circular import

    status = str(status)

    email, _ = queue_email(
        idempotency_key=f"withdrawal-{status}:{withdrawal.pk}",
        recipient=withdrawal.user.email,
        email_type="withdrawal_status",
        payload={
            "withdrawal_pk": str(withdrawal.pk),
            "status": status,
            "reject_reason": reject_reason or "",
        },
    )

    transaction.on_commit(lambda: process_email_outbox.delay(email.pk), robust=True)

    # The same event now also lands in the user's inbox. Approve, reject and
    # paid all pass through here once per status change.
    transaction.on_commit(
        lambda: create_withdrawal_status_notification(
            user=withdrawal.user,
            withdrawal=withdrawal,
            status=status,
            reject_reason=reject_reason,
        ),
        robust=True,
    )
