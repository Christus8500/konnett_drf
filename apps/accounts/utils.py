from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.utils.encoding import force_bytes
from django.utils.html import escape
from django.utils.http import urlsafe_base64_encode

from apps.core.utils import send_email

from apps.accounts.tokens import (
    password_reset_token_generator,
    make_email_change_token,
)
from apps.konnett_points.models import PointWallet


def _date(value):
    # UTC date, e.g. "16 January 2027"
    return value.strftime("%d %B %Y")


def _wallet_points(user):
    wallet = PointWallet.objects.filter(user=user).first()
    return (wallet.available_points + wallet.locked_points) if wallet else 0


def _forfeit_sentence(points):
    if points <= 0:
        return ""
    return (
        f"Your wallet balance of {points:,} points will be permanently forfeited "
        "when the account is deleted."
    )


def send_account_verification_email(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)

    verification_url = (
        f"{settings.EMAIL_LINK_BASE_URL}/landing/verify-email?uid={uid}&token={token}"
    )

    raw_first_name = user.first_name or "there"
    safe_first_name = escape(raw_first_name)
    safe_url = escape(verification_url)

    text_content = (
        f"Hello {raw_first_name},\n\n"
        "Please verify your email address by visiting:\n\n"
        f"{verification_url}\n\n"
        "If you did not create this account, you can ignore this email."
    )

    html_content = f"""
        <h2>Welcome to Konnett!</h2>

        <p>Hello {safe_first_name},</p>

        <p>Thank you for creating a Konnett account.</p>

        <p>Please verify your email address:</p>

        <p>
            <a
                href="{safe_url}"
                style="
                    display: inline-block;
                    padding: 12px 20px;
                    background-color: #000000;
                    color: #ffffff;
                    text-decoration: none;
                    border-radius: 5px;
                "
            >
                Verify My Email
            </a>
        </p>

        <p>If you did not create this account, you can ignore this email.</p>
    """

    # Let exceptions propagate so the outbox worker can retry.
    send_email(
        subject="Verify your Konnett email",
        to=user.email,
        text_content=text_content,
        html_content=html_content,
    )


def send_password_reset_email(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = password_reset_token_generator.make_token(user)

    reset_url = (
        f"{settings.EMAIL_LINK_BASE_URL}/landing/reset-password?uid={uid}&token={token}"
    )

    raw_first_name = user.first_name or "there"
    safe_first_name = escape(raw_first_name)
    safe_url = escape(reset_url)

    text_content = (
        f"Hello {raw_first_name},\n\n"
        "We received a request to reset your Konnett password. "
        "Use the link below to choose a new one:\n\n"
        f"{reset_url}\n\n"
        "This link expires in 24 hours.\n\n"
        "If you did not request this, you can ignore this email. "
        "Your password will not change."
    )

    html_content = f"""
        <h2>Reset your Konnett password</h2>

        <p>Hello {safe_first_name},</p>

        <p>We received a request to reset your password.</p>

        <p>
            <a
                href="{safe_url}"
                style="
                    display: inline-block;
                    padding: 12px 20px;
                    background-color: #000000;
                    color: #ffffff;
                    text-decoration: none;
                    border-radius: 5px;
                "
            >
                Reset My Password
            </a>
        </p>

        <p>This link expires in 24 hours.</p>

        <p>If you did not request this, you can ignore this email.
        Your password will not change.</p>
    """

    send_email(
        subject="Reset your Konnett password",
        to=user.email,
        text_content=text_content,
        html_content=html_content,
    )


def send_email_change_confirmation(user, new_email):
    token = make_email_change_token(user, new_email)
    url = f"{settings.EMAIL_LINK_BASE_URL}/landing/confirm-email-change?token={token}"
    send_email(
        subject="Confirm your new Konnett email",
        to=new_email,
        text_content=(
            f"Hello {user.first_name or 'there'},\n\n"
            f"Confirm this address as your new Konnett email:\n\n{url}\n\n"
            "This link expires in 24 hours. If you did not request this, ignore this email."
        ),
        html_content=(
            f"<p>Hello {escape(user.first_name or 'there')},</p>"
            f'<p><a href="{escape(url)}">Confirm my new email</a></p>'
            "<p>This link expires in 24 hours. If you did not request this, ignore this email.</p>"
        ),
    )


def send_email_change_notice(user, new_email, to_email):
    # Goes to the OLD address so the real owner can react.
    send_email(
        subject="Email change requested on your Konnett account",
        to=to_email,
        text_content=(
            f"Hi {user.first_name or 'there'},\n\n"
            f"A request was made to change your account email to {new_email}.\n"
            "If this was not you, change your password immediately."
        ),
        html_content=(
            f"<p>Hi {escape(user.first_name or 'there')},</p>"
            f"<p>A request was made to change your account email to "
            f"<strong>{escape(new_email)}</strong>.</p>"
            "<p>If this was not you, change your password immediately.</p>"
        ),
    )


def send_bank_details_changed_email(user):
    raw_first_name = user.first_name or "there"
    safe_first_name = escape(raw_first_name)

    # Read at send time, never stored in the outbox payload.
    last4 = (user.account_number or "")[-4:]
    text_account = f"The new account ends in {last4}.\n" if last4 else ""
    html_account = (
        f"<p>The new account ends in <strong>{escape(last4)}</strong>.</p>"
        if last4
        else ""
    )

    send_email(
        subject="Bank details changed on your Konnett account",
        to=user.email,
        text_content=(
            f"Hi {raw_first_name},\n\n"
            "The bank details on your Konnett account were just changed.\n"
            f"{text_account}\n"
            "If you made this change, no action is needed.\n"
            "If this was not you, change your password immediately and contact support."
        ),
        html_content=(
            f"<p>Hi {safe_first_name},</p>"
            "<p>The bank details on your Konnett account were just changed.</p>"
            f"{html_account}"
            "<p>If you made this change, no action is needed.</p>"
            "<p>If this was not you, change your password immediately "
            "and contact support.</p>"
        ),
    )


def send_account_deletion_scheduled_email(user):
    name = user.first_name or "there"
    date = _date(user.deletion_scheduled_for)
    forfeit = _forfeit_sentence(_wallet_points(user))

    text = (
        f"Hello {name},\n\n"
        "We received a request to delete your Konnett account. Your account has "
        f"been deactivated and will be permanently deleted on {date} (UTC).\n\n"
        + (f"{forfeit}\n\n" if forfeit else "")
        + "To keep your account, open the Konnett app and choose Restore account, "
        f"then sign in with your email and password before {date}.\n\n"
        "If you did not make this request, restore your account straight away "
        "and change your password."
    )
    html = (
        "<h2>Your Konnett account is scheduled for deletion</h2>"
        f"<p>Hello {escape(name)},</p>"
        "<p>We received a request to delete your Konnett account. Your account has "
        f"been deactivated and will be permanently deleted on <strong>{escape(date)}</strong> (UTC).</p>"
        + (f"<p>{escape(forfeit)}</p>" if forfeit else "")
        + "<p>To keep your account, open the Konnett app and choose "
        f"<strong>Restore account</strong>, then sign in before {escape(date)}.</p>"
        "<p>If you did not make this request, restore your account straight away "
        "and change your password.</p>"
    )
    send_email(
        subject="Your Konnett account is scheduled for deletion",
        to=user.email,
        text_content=text,
        html_content=html,
    )


def send_account_deletion_reminder_email(user):
    name = user.first_name or "there"
    date = _date(user.deletion_scheduled_for)
    forfeit = _forfeit_sentence(_wallet_points(user))

    text = (
        f"Hello {name},\n\n"
        f"This is a reminder that your Konnett account will be permanently "
        f"deleted on {date} (UTC).\n\n"
        + (f"{forfeit}\n\n" if forfeit else "")
        + "To keep it, open the Konnett app and choose Restore account before then."
    )
    html = (
        "<h2>Your Konnett account will be deleted soon</h2>"
        f"<p>Hello {escape(name)},</p>"
        "<p>This is a reminder that your account will be permanently deleted on "
        f"<strong>{escape(date)}</strong> (UTC).</p>"
        + (f"<p>{escape(forfeit)}</p>" if forfeit else "")
        + "<p>To keep it, open the Konnett app and choose "
        "<strong>Restore account</strong> before then.</p>"
    )
    send_email(
        subject="Reminder: your Konnett account will be deleted soon",
        to=user.email,
        text_content=text,
        html_content=html,
    )


def send_account_restored_email(user):
    name = user.first_name or "there"
    text = (
        f"Hello {name},\n\nYour Konnett account has been restored and you can "
        "sign in again.\n\nIf this was not you, change your password immediately."
    )
    html = (
        "<h2>Your Konnett account has been restored</h2>"
        f"<p>Hello {escape(name)},</p>"
        "<p>You can sign in again.</p>"
        "<p>If this was not you, change your password immediately.</p>"
    )
    send_email(
        subject="Your Konnett account has been restored",
        to=user.email,
        text_content=text,
        html_content=html,
    )
