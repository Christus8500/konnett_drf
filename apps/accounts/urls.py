from django.urls import path, include
from rest_framework.routers import SimpleRouter

from apps.accounts.views import (
    AcceptTermsView,
    AccountDeletionPreviewView,
    AccountDeletionRequestView,
    AccountRestoreView,
    AccountsTokenRefreshView,
    LogoutView,
    RegisterView,
    LoginView,
    ResendEmailVerification,
    UserView,
    UserViewSet,
    VerifyEmailView,
    PasswordResetRequestView,
    PasswordResetConfirmView,
    AuthenticatedPasswordResetView,
    EmailChangeRequestView,
    EmailChangeConfirmView,
)

router = SimpleRouter()
# router = DefaultRouter() //Use for browsable API, but it adds an extra route for the root view, which we don't need.
router.register("users", UserViewSet, basename="user")

urlpatterns = [
    path("", include(router.urls)),
    path("register/", RegisterView.as_view(), name="register"),
    path("terms/accept/", AcceptTermsView.as_view(), name="accept-terms"),
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("me/", UserView.as_view(), name="me"),
    path(
        "me/deletion-preview/",
        AccountDeletionPreviewView.as_view(),
        name="account-deletion-preview",
    ),
    path("me/delete/", AccountDeletionRequestView.as_view(), name="account-delete"),
    path("restore/", AccountRestoreView.as_view(), name="account-restore"),
    path("token/refresh/", AccountsTokenRefreshView.as_view(), name="token_refresh"),
    path(
        "verify-email/",
        VerifyEmailView.as_view(),
        name="verify-email",
    ),
    path(
        "email-verification/resend",
        ResendEmailVerification.as_view(),
        name="resend-email-verification-link",
    ),
    path("password-reset/", PasswordResetRequestView.as_view(), name="password-reset"),
    path(
        "password-reset/me/",
        AuthenticatedPasswordResetView.as_view(),
        name="password-reset-me",
    ),
    path(
        "password-reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    path("email-change/", EmailChangeRequestView.as_view(), name="email-change"),
    path(
        "email-change/confirm/",
        EmailChangeConfirmView.as_view(),
        name="email-change-confirm",
    ),
]
