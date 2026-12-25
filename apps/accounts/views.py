import hashlib
import logging
import time
from uuid import uuid4

from django.conf import settings
from django.db import transaction, IntegrityError
from django.contrib.auth.tokens import default_token_generator
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.core.exceptions import ValidationError as DjangoValidationError

from rest_framework import mixins, viewsets, generics, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, IsAdminUser, AllowAny
from rest_framework.throttling import ScopedRateThrottle, UserRateThrottle

from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)

from apps.core.utils import (
    FORBIDDEN,
    THROTTLED,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    detail_response,
    get_cache,
    set_cache,
)
from apps.core.choices import MailboxKind

from apps.accounts.tokens import blacklist_all_tokens
from apps.accounts.deletion import (
    DeletionBlocked,
    RestoreNotPossible,
    build_deletion_preview,
    request_account_deletion,
    restore_account,
)
from apps.accounts.serializers import (
    AcceptTermsSerializer,
    AccountDeletionBlockedSerializer,
    AccountDeletionPreviewSerializer,
    AccountDeletionRequestSerializer,
    AccountDeletionResponseSerializer,
    AccountPendingDeletionSerializer,
    AccountRestoreSerializer,
    ErrorResponseSerializer,
    LoginResponseSerializer,
    LogoutSerializer,
    MessageResponseSerializer,
    RegisterResponseSerializer,
    RegisterSerializer,
    LoginSerializer,
    ResendEmailVerificationSerializer,
    UserSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    EmailChangeRequestSerializer,
    EmailChangeConfirmSerializer,
)
from apps.accounts.models import User

from apps.mails.services import create_mailbox_message, queue_email
from apps.mails.tasks import process_email_outbox

logger = logging.getLogger(__name__)


def _reject_staff(user):
    if user.is_staff:
        raise PermissionDenied("Admin accounts cannot be deleted here.")


def _client_ip(request):
    # PythonAnywhere's load balancer puts the real client IP in X-Real-IP.
    # Falls back to REMOTE_ADDR for local development.
    return request.META.get("HTTP_X_REAL_IP") or request.META.get(
        "REMOTE_ADDR", "unknown"
    )


# Create your views here.
def _queue_password_reset(user):
    # Time bucket: repeated requests within 5 minutes collapse into one email,
    # while a later request is allowed to send a fresh one.
    bucket = int(time.time() // 300)
    outbox_email, _ = queue_email(
        idempotency_key=f"password-reset:{user.pk}:{bucket}",
        recipient=user.email,
        email_type="password_reset",
        payload={"user_id": str(user.pk)},
    )
    transaction.on_commit(
        lambda email_id=outbox_email.pk: process_email_outbox.delay(email_id),
        robust=True,
    )


# UserViewSet: A viewset that allows listing, retrieving, updating, and deleting user instances. Only accessible by admin users.
@extend_schema_view(
    list=extend_schema(
        tags=["Users (admin)"],
        summary="List all users",
        description="Returns all users. Cached. Admin only.",
        responses={
            200: UserSerializer(many=True),
            401: UNAUTHORIZED,
            403: FORBIDDEN,
        },
    ),
    retrieve=extend_schema(
        tags=["Users (admin)"],
        summary="Retrieve a user",
        responses={
            200: UserSerializer,
            401: UNAUTHORIZED,
            403: FORBIDDEN,
            404: OpenApiResponse(description="User not found."),
        },
    ),
    destroy=extend_schema(
        tags=["Users (admin)"],
        summary="Delete a user",
        responses={
            204: OpenApiResponse(description="User deleted."),
            401: UNAUTHORIZED,
            403: FORBIDDEN,
            404: OpenApiResponse(description="User not found."),
        },
    ),
)
class UserViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = [IsAdminUser]
    http_method_names = ["get", "delete"]

    def list(self, request, *args, **kwargs):
        cache_key = "admin:users"

        cached_data = get_cache(cache_key)
        if cached_data is not None:
            logger.debug("Admin user list served from cache")
            return Response(cached_data)

        queryset = self.get_queryset()
        serializer = self.get_serializer(queryset, many=True)

        set_cache(cache_key, serializer.data, timeout=settings.BIG_CACHE_TIMEOUT)

        return Response(serializer.data)

    def perform_destroy(self, instance):
        # Audit trail: who deleted whom.
        logger.warning(
            "User deleted by admin admin_id=%s deleted_user_id=%s",
            self.request.user.pk,
            instance.pk,
        )
        super().perform_destroy(instance)


# RegisterView: A view for handling user registration requests. Accessible by any user.
# NOTE: the decorator is on the class (not on create()) because spectacular
# resolves the HTTP-method handler (post), and create() is only called by it.
@extend_schema(
    tags=["Auth"],
    summary="Register a new user",
    description=(
        "Creates a user, returns JWT tokens, and queues an account "
        "verification email. `accept_terms` must be true."
    ),
    request=RegisterSerializer,
    responses={
        201: RegisterResponseSerializer,
        400: VALIDATION_ERROR,
    },
)
class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]

    # Overriding create() to handle user registration. It validates the incoming data, creates a new user instance, generates JWT tokens for the user, and returns a response with the created user's data and tokens.
    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        refresh = RefreshToken.for_user(user)

        transaction.on_commit(
            lambda: create_mailbox_message(
                user=user,
                subject="Account Created",
                body="Your account was created successfully",
                kind=MailboxKind.ACCOUNT,
            )
        )

        # Queue verification email after the transaction is committed
        email, _ = queue_email(
            idempotency_key=f"account-verification:{user.pk}",
            recipient=user.email,
            email_type="account_verification",
            payload={"user_id": str(user.pk)},
        )

        transaction.on_commit(
            lambda email_id=email.pk: process_email_outbox.delay(email_id),
            robust=True,
        )
        transaction.on_commit(
            lambda: logger.info(
                "User registered user_id=%s verification_outbox_id=%s",
                user.pk,
                email.pk,
            )
        )

        return Response(
            {
                "message": "Registration successful.",
                "user": UserSerializer(user).data,
                "refresh": str(refresh),
                "access": str(refresh.access_token),
            },
            status=status.HTTP_201_CREATED,
        )


@extend_schema(
    tags=["Auth"],
    summary="Accept the current terms",
    description=(
        "Records that the signed-in user accepts the current Terms of Service "
        "and Privacy Policy. Call it when `user.terms_version` differs from "
        "`legal.terms_version` in the config (existing users, or after the "
        "terms changed). Returns the updated user."
    ),
    request=AcceptTermsSerializer,
    responses={
        200: UserSerializer,
        400: VALIDATION_ERROR,
        401: UNAUTHORIZED,
        429: THROTTLED,
    },
)
class AcceptTermsView(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "accept_terms"

    def post(self, request):
        serializer = AcceptTermsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        user.terms_accepted_at = timezone.now()
        user.terms_version = serializer.validated_data["terms_version"]
        user.save(update_fields=["terms_accepted_at", "terms_version", "updated_at"])
        return Response(UserSerializer(user).data)


@extend_schema(
    tags=["Auth"],
    summary="Resend the verification email",
    description=(
        "Sends a new verification link to the account's current email "
        "address. Taps within the same minute reuse the email already "
        "queued, so the app should wait 60 seconds between requests. "
        "Limited to 5 per hour."
    ),
    request=None,
    responses={
        200: ResendEmailVerificationSerializer,
        400: detail_response("The email address is already verified."),
        401: UNAUTHORIZED,
        429: THROTTLED,
    },
)
class ResendEmailVerification(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email_verification"

    def post(self, request):
        user = request.user
        if user.email_verified:
            raise ValidationError({"detail": "Your email address is already verified."})

        bucket = int(time.time() // 60)
        with transaction.atomic():
            email, _ = queue_email(
                idempotency_key=f"account-verification:{user.pk}:{bucket}",
                recipient=user.email,
                email_type="account_verification",
                payload={"user_id": str(user.pk)},
            )
            transaction.on_commit(
                lambda email_id=email.pk: process_email_outbox.delay(email_id),
                robust=True,
            )

        logger.info(
            "Email verification mail queued user_id=%s outbox_id=%s",
            user.pk,
            email.pk,
        )
        return Response(
            {"message": "Email verification link successfully sent."},
            status=status.HTTP_200_OK,
        )


# LoginView: A view for handling user login requests. Only accessible by any user.
class LoginView(APIView):
    permission_classes = [AllowAny]

    # Overriding post() to handle user login. It validates the incoming data, authenticates the user, generates JWT tokens for the authenticated user, and returns a response with the user's data and tokens.
    @extend_schema(
        tags=["Auth"],
        summary="Log in",
        description="Authenticates with credentials and returns JWT tokens.",
        request=LoginSerializer,
        responses={
            200: LoginResponseSerializer,
            400: OpenApiResponse(
                description="Invalid credentials or malformed request."
            ),
            403: OpenApiResponse(
                response=AccountPendingDeletionSerializer,
                description=(
                    "The credentials are correct but the account is scheduled for "
                    "deletion. Offer the user `POST /api/v1/accounts/restore/`."
                ),
            ),
        },
    )
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            # Don't log the submitted email/password.
            logger.warning("Failed login attempt ip=%s", _client_ip(request))
            raise

        user = serializer.validated_data["user"]

        refresh = RefreshToken.for_user(user)

        logger.info("User logged in user_id=%s", user.pk)

        return Response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
                "user": UserSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    tags=["Auth"],
    summary="Log out",
    description=(
        "Revokes the refresh token (or all of the user's refresh tokens when "
        "`all_devices` is true). Needs no access token. Always answers 200 for "
        "a well-formed request, even if the token was already expired or "
        "revoked. Discard both tokens on the device afterwards. The access "
        "token stays valid until it expires (30 minutes)."
    ),
    request=LogoutSerializer,
    responses={
        200: detail_response("Logged out."),
        400: VALIDATION_ERROR,
        429: THROTTLED,
    },
)
class LogoutView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []  # an expired access token must not block logout
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "logout"

    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            token = RefreshToken(serializer.validated_data["refresh"])
        except TokenError:
            return Response({"detail": "Logged out."}, status=status.HTTP_200_OK)

        if serializer.validated_data["all_devices"]:
            user_id = token.get(api_settings.USER_ID_CLAIM)
            for outstanding in OutstandingToken.objects.filter(user_id=user_id):
                BlacklistedToken.objects.get_or_create(token=outstanding)
        else:
            token.blacklist()

        return Response({"detail": "Logged out."}, status=status.HTTP_200_OK)


@extend_schema(
    tags=["Auth"],
    summary="Refresh the access token",
    description=(
        "Send the refresh token to get a new access token. Refresh tokens "
        "rotate: the response also holds a NEW refresh token, and the old one "
        "stops working. Store both and never retry with the old refresh token. "
        "Send one refresh at a time, because two parallel requests with the "
        "same token make the second fail."
    ),
    responses={
        200: TokenRefreshSerializer,
        401: OpenApiResponse(
            description="Invalid, expired or already used refresh token. Sign the user out."
        ),
    },
)
class AccountsTokenRefreshView(TokenRefreshView):
    pass


# UserView: A view for retrieving the currently authenticated user's information. Only accessible by authenticated users.
@extend_schema(
    tags=["Users"],
    summary="Get current user",
    description="Returns the currently authenticated user. Cached.",
    responses={200: UserSerializer, 401: UNAUTHORIZED},
)
class UserView(generics.RetrieveAPIView):
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return self.request.user

    def retrieve(self, request, *args, **kwargs):
        user_id = request.user.id
        cache_key = f"user:{user_id}"

        cached_data = get_cache(cache_key)

        if cached_data is not None:
            logger.debug("Current user served from cache user_id=%s", user_id)
            return Response(cached_data)

        instance = self.get_object()
        serializer = self.get_serializer(instance)

        set_cache(
            cache_key,
            serializer.data,
            timeout=settings.BIG_CACHE_TIMEOUT,
        )

        return Response(serializer.data)


class VerifyEmailView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email_verification"

    @extend_schema(
        tags=["Auth"],
        summary="Verify email address",
        description="Confirms a user's email using the link sent after registration.",
        parameters=[
            OpenApiParameter(
                name="uid",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="URL-safe base64 encoded user ID.",
            ),
            OpenApiParameter(
                name="token",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Verification token.",
            ),
        ],
        responses={
            200: MessageResponseSerializer,
            400: ErrorResponseSerializer,
        },
    )
    def get(self, request):
        uid = request.query_params.get("uid")
        token = request.query_params.get("token")

        if not uid or not token:
            logger.warning(
                "Email verification missing params ip=%s", _client_ip(request)
            )
            return Response(
                {"error": "Invalid verification link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_id = force_str(urlsafe_base64_decode(uid))

            user = User.objects.get(pk=user_id)

        except (
            TypeError,
            ValueError,
            OverflowError,
            DjangoValidationError,
            User.DoesNotExist,
        ):
            logger.warning(
                "Email verification with unknown/malformed uid ip=%s",
                _client_ip(request),
            )
            return Response(
                {"error": "Invalid verification link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if user.email_verified:
            return Response(
                {"message": "Email is already verified."},
                status=status.HTTP_200_OK,
            )

        if not default_token_generator.check_token(
            user,
            token,
        ):
            logger.warning(
                "Email verification with invalid/expired token user_id=%s ip=%s",
                user.pk,
                _client_ip(request),
            )
            return Response(
                {"error": "Invalid or expired verification link."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.email_verified = True

        user.save(update_fields=["email_verified", "updated_at"])

        logger.info("Email verified user_id=%s", user.pk)

        return Response(
            {"message": "Email verified successfully."},
            status=status.HTTP_200_OK,
        )


# ---------- Password reset ----------
class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    @extend_schema(
        tags=["Password"],
        summary="Request a password reset email",
        description=(
            "Always returns 200 whether or not the account exists, so that "
            "registered emails cannot be enumerated."
        ),
        request=PasswordResetRequestSerializer,
        responses={
            200: MessageResponseSerializer,
            400: VALIDATION_ERROR,
            429: THROTTLED,
        },
    )
    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        user = User.objects.filter(email__iexact=email, is_active=True).first()

        if user:
            _queue_password_reset(user)
        else:
            # Server-side only; the client response is identical either way.
            # Email intentionally not logged.
            logger.info(
                "Password reset requested for unknown/inactive account ip=%s",
                _client_ip(request),
            )

        # Same response whether or not the account exists, so emails can't be enumerated.
        return Response(
            {
                "message": "If an account with that email exists, a reset link has been sent."
            },
            status=status.HTTP_200_OK,
        )


class AuthenticatedPasswordResetView(APIView):
    """Logged-in user asks for a reset link from settings. No email input needed."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    @extend_schema(
        tags=["Password"],
        summary="Request a password reset email (authenticated)",
        description="Sends a reset link to the authenticated user's email. No request body.",
        request=None,
        responses={
            200: MessageResponseSerializer,
            401: UNAUTHORIZED,
            429: THROTTLED,
        },
    )
    def post(self, request):
        _queue_password_reset(request.user)
        return Response(
            {"message": "A reset link was sent to your email address."},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    @extend_schema(
        tags=["Password"],
        summary="Confirm a password reset",
        description=(
            "Sets a new password using the uid/token from the reset email. "
            "All of the user's sessions are signed out, so they must log in again."
        ),
        request=PasswordResetConfirmSerializer,
        responses={
            200: MessageResponseSerializer,
            400: OpenApiResponse(description="Invalid/expired token or weak password."),
            429: THROTTLED,
        },
    )
    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            logger.warning(
                "Password reset confirm failed validation ip=%s",
                _client_ip(request),
            )
            raise
        with transaction.atomic():
            user = serializer.save()
            blacklist_all_tokens(user)

        # Notify the user in their mailbox.
        create_mailbox_message(
            user=user,
            subject="Password changed",
            body="Your password was changed successfully.",
            kind=MailboxKind.ACCOUNT,
        )

        return Response(
            {"message": "Password has been reset successfully."},
            status=status.HTTP_200_OK,
        )


# ---------- Email change ----------
class EmailChangeRequestView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email_change"

    @extend_schema(
        tags=["Email change"],
        summary="Request an email address change",
        description=(
            "Sends a confirmation link to the new address and a notice to "
            "the current address."
        ),
        request=EmailChangeRequestSerializer,
        responses={
            200: MessageResponseSerializer,
            400: VALIDATION_ERROR,
            401: UNAUTHORIZED,
            429: THROTTLED,
        },
    )
    def post(self, request):
        serializer = EmailChangeRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        user = request.user
        new_email = serializer.validated_data["new_email"]

        bucket = int(time.time() // 300)
        email_hash = hashlib.sha256(new_email.lower().encode()).hexdigest()[:16]
        key_suffix = f"{user.pk}:{email_hash}:{bucket}"

        with transaction.atomic():
            confirm_mail, _ = queue_email(
                idempotency_key=f"email-change:{key_suffix}",
                recipient=new_email,
                email_type="email_change",
                payload={"user_id": str(user.pk), "new_email": new_email},
            )
            notice_mail, _ = queue_email(
                idempotency_key=f"email-change-notice:{key_suffix}",
                recipient=user.email,
                email_type="email_change_notice",
                payload={"user_id": str(user.pk), "new_email": new_email},
            )
            for mail_obj in (confirm_mail, notice_mail):
                transaction.on_commit(
                    lambda eid=mail_obj.pk: process_email_outbox.delay(eid),
                    robust=True,
                )

        # Only the hash of the new address is logged, never the address itself.
        logger.info(
            "Email change requested user_id=%s new_email_hash=%s "
            "confirm_outbox_id=%s (created=%s) notice_outbox_id=%s (created=%s)",
            user.pk,
            email_hash,
            confirm_mail.pk,
            confirm_mail.created_at,
            notice_mail.pk,
            notice_mail.created_at,
        )

        return Response(
            {"message": "A confirmation link was sent to your new email address."},
            status=status.HTTP_200_OK,
        )


class EmailChangeConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email_change"

    @extend_schema(
        tags=["Email change"],
        summary="Confirm an email address change",
        description="Applies the pending email change using the token from the confirmation email.",
        request=EmailChangeConfirmSerializer,
        responses={
            200: MessageResponseSerializer,
            400: OpenApiResponse(
                description=(
                    "Invalid/expired token (field errors), or the email is "
                    'already taken (`{"error": "Email already exists."}`).'
                )
            ),
            429: THROTTLED,
        },
    )
    def post(self, request):
        serializer = EmailChangeConfirmSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            logger.warning(
                "Email change confirm failed validation ip=%s",
                _client_ip(request),
            )
            raise
        try:
            serializer.save()
        except IntegrityError:  # race with another signup using the same email
            logger.warning(
                "Email change confirm hit IntegrityError (email already taken) ip=%s",
                _client_ip(request),
            )
            return Response(
                {"error": "Email already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        logger.info("Email change confirmed ip=%s", _client_ip(request))
        return Response(
            {"message": "Email updated successfully."},
            status=status.HTTP_200_OK,
        )


# ---------- Account Deletion ----------
class AccountDeletionPreviewView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    @extend_schema(
        tags=["Users"],
        summary="Preview account deletion",
        description=(
            "Call this before the confirmation screen. Everything the app shows "
            "comes from this response: `warnings` (already worded, most "
            "important first), `will_be_deleted` and `will_be_kept`. A non-empty "
            "`blockers` list means deletion cannot proceed now. When "
            "`acknowledgement_required` is true, the delete request must send "
            "`acknowledge_forfeit: true`. If `wallet.can_withdraw_first` is true, "
            "offer the user a withdrawal before they delete."
        ),
        responses={
            200: AccountDeletionPreviewSerializer,
            401: UNAUTHORIZED,
            403: OpenApiResponse(description="Admin accounts cannot be deleted here."),
            429: THROTTLED,
        },
    )
    def get(self, request):
        _reject_staff(request.user)
        data = AccountDeletionPreviewSerializer(
            build_deletion_preview(request.user)
        ).data
        return Response(data)


class AccountDeletionRequestView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "account_deletion"

    @extend_schema(
        tags=["Users"],
        summary="Delete my account",
        description=(
            "Starts the deletion. The account is deactivated immediately, the "
            "user's pending and open jobs are cancelled, pending offers are "
            "withdrawn, all sessions are signed out and a confirmation email is "
            "sent. After `deletion_scheduled_for` the account is anonymized and "
            "any wallet balance is forfeited. Until then the user can restore "
            "it with `POST /api/v1/accounts/restore/`. Call "
            "`GET /api/v1/accounts/me/deletion-preview/` first. Cancelled jobs and "
            "withdrawn offers are not brought back by a restore."
        ),
        request=AccountDeletionRequestSerializer,
        responses={
            200: AccountDeletionResponseSerializer,
            400: OpenApiResponse(
                response=AccountDeletionBlockedSerializer,
                description=(
                    "Either a validation error (wrong `password`, missing "
                    "`acknowledge_forfeit`) mapping field names to messages, or "
                    "`{detail, blockers}` when the account cannot be deleted yet."
                ),
            ),
            401: UNAUTHORIZED,
            403: OpenApiResponse(description="Admin accounts cannot be deleted here."),
            429: THROTTLED,
        },
    )
    def post(self, request):
        _reject_staff(request.user)
        serializer = AccountDeletionRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        try:
            scheduled_for = request_account_deletion(request.user)
        except DeletionBlocked as exc:
            return Response(
                {
                    "detail": "Your account cannot be deleted yet.",
                    "blockers": exc.blockers,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = AccountDeletionResponseSerializer(
            {
                "message": (
                    "Your account has been deactivated and will be permanently "
                    "deleted on the date shown. Sign in again before then to "
                    "restore it."
                ),
                "deletion_scheduled_for": scheduled_for,
            }
        ).data
        return Response(data, status=status.HTTP_200_OK)


class AccountRestoreView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []  # a stale or revoked token must not block this
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "account_restore"

    @extend_schema(
        tags=["Users"],
        summary="Restore an account scheduled for deletion",
        description=(
            "Works only during the grace period after a deletion request. "
            "Does not log the user in: call the login endpoint afterwards. The "
            "error is deliberately the same for a wrong password, an unknown "
            "email and an account that can no longer be restored."
        ),
        request=AccountRestoreSerializer,
        responses={
            200: detail_response("Account restored. Log in now."),
            400: detail_response(
                "Invalid email or password, or the account cannot be restored."
            ),
            429: THROTTLED,
        },
    )
    def post(self, request):
        serializer = AccountRestoreSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            restore_account(
                serializer.validated_data["email"],
                serializer.validated_data["password"],
            )
        except RestoreNotPossible:
            raise ValidationError(
                {
                    "detail": (
                        "Invalid email or password, or this account can no "
                        "longer be restored."
                    )
                }
            )
        return Response(
            {"detail": "Your account has been restored. You can log in now."},
            status=status.HTTP_200_OK,
        )
