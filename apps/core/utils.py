import os
import uuid
import secrets
import hashlib
import time

from email.utils import formataddr

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone
from django.core.cache import cache
from django.db.models import Avg

from rest_framework import serializers

from drf_spectacular.utils import OpenApiResponse


def generate_reference(prefix="KNT"):
    """
    Generates a unique Konnett reference.

    Example:
        KNT-20260804-9F8A3C7D
    """
    date = timezone.now().strftime("%Y%m%d")
    random_part = secrets.token_hex(4).upper()

    return f"{prefix}-{date}-{random_part}"


# def generate_random_code(length=6):
#     """
#     Generate a random alphanumeric code of a specified length.

#     Args:
#         length (int): The length of the random code to generate. Default is 6.

#     Returns:
#         str: A randomly generated alphanumeric code.
#     """
#     return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


# def calculate_average_rating(queryset):
#     """
#     Calculate the average of a specified field in a Django queryset.

#     Args:
#         queryset (QuerySet): The Django queryset to calculate the average from.

#     Returns:
#         float: The average value of the specified field, or None if the queryset is empty.
#     """
#     return queryset.aggregate(average=Avg("rating"))["average"] or 0


# -- Caching
def get_cache(key):
    return cache.get(key)


def set_cache(key, value, timeout=300):
    cache.set(key, value, timeout)


def delete_cache(key):
    cache.delete(key)


# -- Email Sending
# email sending function that uses Django's EmailMultiAlternatives to send emails with optional HTML content, attachments, and various email headers.
def _normalize_emails(value):
    if not value:
        return []

    if isinstance(value, str):
        return [value]

    return list(value)


def send_email(
    *,
    subject,
    to,
    text_content,
    html_content=None,
    from_email=None,
    from_name=None,
    reply_to=None,
    cc=None,
    bcc=None,
    attachments=None,
):
    to = _normalize_emails(to)

    if not to:
        raise ValueError("At least one recipient email address is required.")

    sender_email = from_email or settings.DEFAULT_FROM_EMAIL
    sender_name = from_name or getattr(settings, "DEFAULT_FROM_NAME", "")

    formatted_sender = formataddr((sender_name, sender_email))

    email = EmailMultiAlternatives(
        subject=subject,
        body=text_content,
        from_email=formatted_sender,
        to=to,
        cc=_normalize_emails(cc),
        bcc=_normalize_emails(bcc),
        reply_to=_normalize_emails(reply_to),
    )

    if html_content:
        email.attach_alternative(html_content, "text/html")

    for attachment in attachments or []:
        email.attach(*attachment)

    sent = email.send(fail_silently=False)

    if sent == 0:
        raise RuntimeError("Email backend reported 0 messages sent.")

    return sent


def unique_filename(filename):
    """Random filename that keeps the (lowercased) extension."""
    extension = os.path.splitext(filename)[1].lower()
    return f"{uuid.uuid4().hex}{extension}"


def mask_account_number(account_number):
    """'0123456789' -> '******6789'"""
    if not account_number:
        return ""
    return "*" * max(len(account_number) - 4, 0) + account_number[-4:]


def cache_version(scope, owner_id):
    key = f"cache-ver:{scope}:{owner_id}"
    version = cache.get(key)
    if version is None:
        version = time.time_ns()
        cache.set(key, version, None)
    return version


def bump_cache_version(scope, owner_id):
    """Makes every cached page for this scope/owner unreachable at once."""
    cache.set(f"cache-ver:{scope}:{owner_id}", time.time_ns(), None)


def versioned_cache_key(scope, owner_id, query_params):
    # Hash the query string so user input never goes into a key directly
    raw = repr(sorted((k, tuple(v)) for k, v in query_params.lists()))
    digest = hashlib.sha256(raw.encode()).hexdigest()[:20]
    return f"{scope}:{owner_id}:v{cache_version(scope, owner_id)}:{digest}"


# ---------- Reusable documented responses ----------
VALIDATION_ERROR = OpenApiResponse(
    description="Validation error. Body maps field names to lists of error messages."
)
UNAUTHORIZED = OpenApiResponse(
    description="Authentication credentials were not provided or are invalid."
)
FORBIDDEN = OpenApiResponse(
    description="You do not have permission to perform this action.")
THROTTLED = OpenApiResponse(description="Too many requests. Try again later.")

class DetailResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()

def detail_response(description):
    return OpenApiResponse(response=DetailResponseSerializer, description=description)

def build_list_cache_key(prefix, request, allowed_params):
    """Same results -> same key: only allowed params, sorted, then hashed."""
    params = sorted(
        (key, tuple(sorted(values)))
        for key, values in request.query_params.lists()
        if key in allowed_params
    )
    digest = hashlib.md5(repr(params).encode(),
                         usedforsecurity=False).hexdigest()
    return f"{prefix}:{digest}"


def paginator_param_names(view):
    """Query parameter names the view's paginator reads (e.g. page, page_size)."""
    paginator = getattr(view, "paginator", None)
    names = set()
    if paginator is not None:
        for attr in ("page_query_param", "page_size_query_param"):
            name = getattr(paginator, attr, None)
            if name:
                names.add(name)
    return names
