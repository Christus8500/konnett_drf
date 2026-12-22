import logging

from django.db import transaction
from django.db.models import F, Q, Case, IntegerField, Prefetch, Count, OuterRef, Subquery, When
from django.utils import timezone
from django.shortcuts import get_object_or_404

from django_filters.rest_framework import DjangoFilterBackend

from rest_framework import viewsets, generics, status, mixins
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.exceptions import ValidationError
from rest_framework.throttling import (
    ScopedRateThrottle,
    UserRateThrottle,
    AnonRateThrottle,
)

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_view,
)

from apps.core.permissions import (
    IsCustomer,
    IsCustomerOwner,
    IsProvider,
    IsVerifiedProvider,
)
from apps.core.choices import (
    JobRequestStatus,
    JobOfferStatus,
    JobDisputeDecision,
    TransactionType,
    UserRole,
    DisputeSource,
)
from apps.core.constants import (
    MAX_JOB_COMPLETION_IMAGES,
    MAX_JOB_REQUEST_IMAGES,
    MAX_JOB_PROGRESS_UPDATES,
)
from apps.core.utils import THROTTLED, UNAUTHORIZED

from apps.accounts.models import User

from apps.jobs.models import (
    JobRequest,
    JobRequestImage,
    JobRequestOffer,
    JobDispute,
    JobCompletionImage,
    ProviderRating,
)
from apps.jobs.mixins import JobRequestMixin, ProviderMixin
from apps.jobs.serializers import (
    AdminJobListSerializer,
    CustomerJobListSerializer,
    JobCompletionConfirmedResponseSerializer,
    JobDisputeListSerializer,
    JobRequestReadSerializer,
    JobRequestWriteSerializer,
    JobRequestImageSerializer,
    JobCompletionImageSerializer,
    JobConfirmCompletionSerializer,
    JobRequestOfferSerializer,
    JobDisputeSerializer,
    AdminJobDisputeSerializer,
    JobsDetailResponseSerializer,
    JobRatingSerializer,
    ProviderBrowseJobDetailSerializer,
    ProviderBrowseJobListSerializer,
    ProviderJobDetailSerializer,
    ProviderJobListSerializer,
    ProviderOfferListSerializer,
    ProviderRatingSerializer,
    JobProgressUpdateSerializer,
    ProviderDisputeResponseSerializer,
    JobStartedResponseSerializer,
)
from apps.jobs.filters import JobDisputeFilter, JobFilter
from apps.jobs.notifications import (
    create_dispute_cancelled_provider_notification,
    create_dispute_refunded_customer_notification,
    create_dispute_released_customer_notification,
    create_dispute_released_provider_notification,
    create_job_completion_approved_notification,
    create_job_completion_request_notification,
    create_job_created_notification,
    create_job_new_offer_notification,
    create_job_offer_accepted_notification,
    create_job_offer_rejected_notification,
    create_job_updated_notification,
    create_job_cancelled_notification,
    create_dispute_response_admin_notification,
    create_dispute_partial_customer_notification,
    create_dispute_partial_provider_notification,
    notify_dispute_opened,
)
from apps.jobs.services import cancel_job_request, create_provider_rating

from apps.konnett_points.utils import (
    pay_provider,
    pay_provider_partial,
    reserve_job_points,
    adjust_reserved_points,
    release_reserved_points,
)

from apps.providers.models import ProviderProfile

logger = logging.getLogger(__name__)


def get_user_role(user):
    """Same precedence as the old get_queryset: staff, customer, provider."""
    if user.is_staff:
        return "staff"
    if hasattr(user, "customer_profile"):
        return "customer"
    if hasattr(user, "provider_profile"):
        return "provider"
    return None


def _detail(description):
    return OpenApiResponse(
        response=JobsDetailResponseSerializer, description=description
    )


def _path_uuid(name, description):
    return OpenApiParameter(
        name=name,
        type=OpenApiTypes.UUID,
        location=OpenApiParameter.PATH,
        description=description,
    )


# --------------------------------------------------------------------------
# DOCS
# --------------------------------------------------------------------------
JOB_ID = _path_uuid("id", "Job ID.")
DISPUTE_ID = _path_uuid("id", "Dispute ID.")
OFFER_ID = _path_uuid("id", "Offer ID.")
IMAGE_ID = _path_uuid("id", "Image ID.")
PROVIDER_ID = _path_uuid("provider_id", "Provider profile ID.")

JOB_NOT_FOUND = OpenApiResponse(description="Job not found.")
JOB_OR_PROVIDER_NOT_FOUND = OpenApiResponse(
    description="Job not found, or it has no accepted provider."
)
OFFER_NOT_FOUND = OpenApiResponse(description="Offer not found.")
STATE_ERROR_NOTE = (
    " State errors (wrong job/offer status) are returned as a JSON array of "
    'messages, e.g. ["This job is not open."]; other failures use {"detail": "..."}.'
)
BAD_STATE = OpenApiResponse(
    description="The job or offer is not in a state that allows this action."
    + STATE_ERROR_NOTE
)
NOT_ALLOWED = OpenApiResponse(
    response=JobsDetailResponseSerializer,
    description=(
        "Wrong role, or you do not own this job, offer or dispute "
        '(e.g. {"detail": "You do not own this job."}).'
    ),
)
JOB_LIST_ITEM = PolymorphicProxySerializer(
    component_name="JobListItem",
    serializers=[
        CustomerJobListSerializer,
        AdminJobListSerializer,
        ProviderBrowseJobListSerializer,
    ],
    resource_type_field_name=None,
)
JOB_DETAIL = PolymorphicProxySerializer(
    component_name="JobDetail",
    serializers=[JobRequestReadSerializer, ProviderBrowseJobDetailSerializer],
    resource_type_field_name=None,
)


# Create your views here.


@extend_schema_view(
    list=extend_schema(
        tags=["Jobs"],
        summary="List jobs",
        description=(
            "The response shape depends on the caller's role. "
            "Customers get their own jobs (`CustomerJobListSerializer`: card fields "
            "and `offers_count` of pending offers). Staff get all jobs (same card "
            "plus the customer's full name). Verified providers get only `pending` "
            "and `open` jobs (card fields, the customer's first name and "
            "`my_offer_status`, their own offer's status or null). Jobs a provider "
            "was accepted for are at `GET /api/v1/jobs/provider/my-jobs/`. Use "
            "`GET /api/v1/jobs/{id}/` for the full job. Supports the filter query "
            "parameters, `search` (title, description) and `ordering` "
            "(`created_at`, `points_amount`). Paginated."
        ),
        responses={
            200: JOB_LIST_ITEM,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            429: THROTTLED,
        },
    ),
    retrieve=extend_schema(
        tags=["Jobs"],
        summary="Get a job",
        description=(
            "Customers (own jobs) and staff get the full job: offers, progress "
            "updates, completion images, dispute id and `can_rate`. Verified "
            "providers get a reduced view of `pending` and `open` jobs: "
            "area-level locations, the customer's first name and `my_offer` (their "
            "own offer, or null). For a job the provider was accepted for, use "
            "`GET /api/v1/jobs/provider/my-jobs/{id}/`."
        ),
        responses={
            200: JOB_DETAIL,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    ),
    create=extend_schema(
        tags=["Jobs"],
        summary="Create a job (customers)",
        description=(
            "multipart/form-data with at least one `images` file. Reserves the "
            "job's points from the customer's wallet."
        ),
        request=JobRequestWriteSerializer,
        responses={
            201: JobRequestReadSerializer,  # CHANGED (was JobRequestWriteSerializer)
            400: OpenApiResponse(
                description="Validation error, e.g. insufficient available points."
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            429: THROTTLED,
        },
    ),
    partial_update=extend_schema(
        tags=["Jobs"],
        summary="Update a job (owner, pending only)",
        description="Adjusts the reserved points if `points_amount` changes.",
        request=JobRequestWriteSerializer,
        responses={
            200: JobRequestReadSerializer,  # CHANGED (was JobRequestWriteSerializer)
            400: OpenApiResponse(
                description=(
                    "Validation error, or the job can no longer be edited."
                    + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    ),
    destroy=extend_schema(
        tags=["Jobs"],
        summary="Cancel a job (owner, pending or open only)",
        description="Releases the reserved points and rejects all pending offers.",
        responses={
            204: OpenApiResponse(description="Job cancelled."),
            400: BAD_STATE,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    ),
)
class JobRequestViewSet(JobRequestMixin, viewsets.ModelViewSet):
    http_method_names = ["post", "get", "patch", "delete"]
    parser_classes = [MultiPartParser, FormParser]

    # Without this, the router's default pk pattern also matches words like
    # "disputes" in /api/v1/jobs/disputes/ and sends them to this viewset.
    lookup_value_regex = "[0-9a-fA-F-]{36}"

    filter_backends = [
        DjangoFilterBackend,
        SearchFilter,
        OrderingFilter,
    ]

    filterset_class = JobFilter
    search_fields = ["title", "description"]
    ordering_fields = ["created_at", "points_amount"]
    throttle_scope = "job_mutations"

    # ---- helpers -----------------------------------------------------------
    def _role(self):
        return get_user_role(self.request.user)

    def _scope_to_role(self, queryset, role):
        user = self.request.user
        if role == "staff":
            return queryset
        if role == "customer":
            return queryset.filter(customer=user.customer_profile)
        if role == "provider":
            return queryset.filter(
                status__in=[JobRequestStatus.PENDING, JobRequestStatus.OPEN]
            )
        return queryset.none()

    @staticmethod
    def _ordered_images():
        # Oldest first, so the list thumbnail is the first uploaded image.
        return Prefetch(
            "job_request_images",
            queryset=JobRequestImage.objects.order_by("created_at"),
        )

    def _full_queryset(self):
        """create/update/destroy depend on it."""
        offer_queryset = JobRequestOffer.objects.select_related("provider", "job")
        dispute_queryset = JobDispute.objects.select_related(
            "job", "job__customer__user"
        )
        return JobRequest.objects.select_related(
            "customer",
            "customer__user",
            "category",
            "primary_location",
            "secondary_location",
            "provider_rating",
        ).prefetch_related(
            "job_request_images",
            "job_completion_images",
            "job_progress_updates",
            Prefetch("job_offers", queryset=offer_queryset),
            Prefetch("dispute", queryset=dispute_queryset),
        )

    def _list_queryset(self, role):
        """Lean: no offers list, no progress updates, no completion images."""
        qs = JobRequest.objects.select_related(
            "category", "primary_location", "dispute"
        ).prefetch_related(self._ordered_images())

        if role == "provider":
            provider = self.request.user.provider_profile
            my_offer_status = JobRequestOffer.objects.filter(
                job=OuterRef("pk"), provider=provider
            ).values("status")[:1]
            return qs.select_related("customer__user").annotate(
                my_offer_status=Subquery(my_offer_status)
            )

        qs = qs.annotate(
            offers_count=Count(
                "job_offers",
                filter=Q(job_offers__status=JobOfferStatus.PENDING),
                distinct=True,
            )
        )
        if role == "staff":
            qs = qs.select_related("customer__user")
        return qs

    def _provider_detail_queryset(self):
        provider = self.request.user.provider_profile
        return JobRequest.objects.select_related(
            "customer__user", "category", "primary_location", "secondary_location"
        ).prefetch_related(
            self._ordered_images(),
            Prefetch(
                "job_offers",
                queryset=JobRequestOffer.objects.filter(provider=provider),
                to_attr="my_offers",
            ),
        )

    # ^ get_queryset retrieves the queryset of JobRequest instances based on the authenticated user's role.
    # If the user is a staff member, all job requests are returned.
    # If the user is a customer, only their own job requests are returned.
    # If the user is a provider, only pending job requests are returned.
    def get_queryset(self):
        role = self._role()
        if self.action == "list":
            qs = self._list_queryset(role)
        elif self.action == "retrieve" and role == "provider":
            qs = self._provider_detail_queryset()
        else:
            qs = self._full_queryset()
        return self._scope_to_role(qs, role)

    def get_object(self):
        if self.action in ("partial_update", "destroy"):
            obj = get_object_or_404(
                self.get_queryset().select_for_update(of=("self",)),
                pk=self.kwargs["pk"],
            )
            self.check_object_permissions(self.request, obj)
            return obj
        return super().get_object()

    def get_serializer_class(self):
        if self.action in ("create", "partial_update"):
            return JobRequestWriteSerializer
        if getattr(self, "swagger_fake_view", False):
            return JobRequestReadSerializer

        role = self._role()
        if self.action == "list":
            return {
                "staff": AdminJobListSerializer,
                "customer": CustomerJobListSerializer,
                "provider": ProviderBrowseJobListSerializer,
            }.get(role, CustomerJobListSerializer)
        if self.action == "retrieve" and role == "provider":
            return ProviderBrowseJobDetailSerializer
        return JobRequestReadSerializer

    def get_permissions(self):
        if self.action in ["list", "retrieve"]:
            permission = IsCustomer | IsVerifiedProvider | IsAdminUser
            return [permission()]

        elif self.action in ["partial_update", "destroy"]:
            return [IsCustomerOwner()]

        return [IsCustomer()]

    def get_throttles(self):
        if self.action in ["list", "retrieve"]:
            if self.request.user.is_authenticated:
                return [UserRateThrottle()]
            else:
                return [AnonRateThrottle()]

        if self.action in ["create", "partial_update", "destroy"]:
            return [ScopedRateThrottle()]

        return super().get_throttles()

    def _read_response(self, job, status_code):
        # Re-fetch through get_queryset() so the prefetches the read serializer
        # relies on are in place, and the shape matches GET /jobs/{id}/.
        job = self.get_queryset().get(pk=job.pk)
        data = JobRequestReadSerializer(job, context=self.get_serializer_context()).data
        return Response(data, status=status_code)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return self._read_response(serializer.instance, status.HTTP_201_CREATED)

    @transaction.atomic
    def perform_create(self, serializer):
        images = serializer.validated_data.pop("images", [])

        job = serializer.save(customer=self.request.user.customer_profile)

        JobRequestImage.objects.bulk_create(
            [
                JobRequestImage(
                    job=job,
                    image=image,
                )
                for image in images
            ]
        )

        reserve_job_points(job)

        # Notify customer
        transaction.on_commit(
            lambda: create_job_created_notification(user=self.request.user, job=job)
        )

        logger.info(
            "Job created user_id=%s job_id=%s points=%s images=%s",
            self.request.user.pk,
            job.pk,
            job.points_amount,
            len(images),
        )

    @transaction.atomic
    def perform_update(self, serializer):
        images = serializer.validated_data.pop("images", [])
        job = serializer.save()

        JobRequestImage.objects.bulk_create(
            [JobRequestImage(job=job, image=image) for image in images]
        )

    # ^ partial_update updates a job request instance.
    # It ensures that the job is still pending before allowing the update.
    # If the job is not pending, an error message is returned.
    # Returns the read representation (same shape as GET /jobs/{id}/).
    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        job = self.get_object()
        self.ensure_job_is_pending(job, "This job can no longer be edited.")

        old_points_amount = job.points_amount

        serializer = self.get_serializer(job, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)  # updates `job` in place

        points_changed = job.points_amount != old_points_amount
        if points_changed:
            adjust_reserved_points(job, old_points_amount)

        # Notify customer of job update
        transaction.on_commit(
            lambda: create_job_updated_notification(user=self.request.user, job=job)
        )

        logger.info(
            "Job updated user_id=%s job_id=%s points_changed=%s",
            request.user.pk,
            job.pk,
            points_changed,
        )

        return self._read_response(job, status.HTTP_200_OK)

    # ^ destroy cancels a job request instance.
    # It ensures that the job is still pending or open before allowing the cancellation.
    # If the job is not in one of these states, an error message is returned.
    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        job = self.get_object()
        self.ensure_job_is_pending_or_open(job)

        pending_offers = cancel_job_request(job)

        logger.info(
            "Job cancelled by customer user_id=%s job_id=%s pending_offers_rejected=%s",
            request.user.pk,
            job.pk,
            len(pending_offers),
        )

        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    list=extend_schema(
        tags=["Jobs"],
        summary="List my jobs (provider)",
        description=(
            "Jobs the authenticated provider was accepted for, in any status "
            "(`in_progress`, `awaiting_confirmation`, `completed`, `disputed`, "
            "`cancelled`). Does not require the provider to still be verified. "
            "Returns a lightweight card per job; use "
            "`GET /api/v1/jobs/provider/my-jobs/{id}/` for the full detail. "
            "`provider_earning_points` is null until the provider is paid. "
            "`dispute_id` is null when the job has no dispute, and "
            "`dispute_decision` is null until an admin resolves it. Supports the "
            "job filter query parameters, `search` (title, description) and "
            "`ordering` (`created_at`, `deadline`, `points_amount`; prefix with "
            "`-` for descending). Newest first by default. Paginated."
        ),
        responses={
            200: ProviderJobListSerializer,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            429: THROTTLED,
        },
    ),
    retrieve=extend_schema(
        tags=["Jobs"],
        summary="Get one of my jobs (provider)",
        description=(
            "Full detail of a job the authenticated provider was accepted for: "
            "description, full addresses, the customer's full name, request "
            "images, progress updates, completion images, earnings and dispute "
            "summary. For `pending` and `open` jobs use `GET /api/v1/jobs/{id}/`."
        ),
        responses={
            200: ProviderJobDetailSerializer,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OpenApiResponse(
                description="Job not found, or the provider was not accepted for it."
            ),
            429: THROTTLED,
        },
    ),
)
class ProviderJobsViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    http_method_names = ["get"]
    permission_classes = [IsProvider]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = JobFilter
    search_fields = ["title", "description"]
    ordering_fields = ["created_at", "deadline", "points_amount"]

    def get_throttles(self):
        return [UserRateThrottle()]

    def get_serializer_class(self):
        if self.action == "retrieve":
            return ProviderJobDetailSerializer
        return ProviderJobListSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return JobRequest.objects.none()

        provider = self.request.user.provider_profile
        # One accepted offer per job (unique constraint), so no duplicates.
        qs = JobRequest.objects.filter(
            job_offers__provider=provider,
            job_offers__status=JobOfferStatus.ACCEPTED,
        ).select_related("customer__user", "category", "primary_location", "dispute")

        if self.action == "retrieve":
            return qs.select_related("secondary_location").prefetch_related(
                "job_request_images", "job_completion_images", "job_progress_updates"
            )

        return (
            qs.annotate(
                progress_updates_count=Count("job_progress_updates", distinct=True),
                completion_images_count=Count("job_completion_images", distinct=True),
            )
            .prefetch_related(
                Prefetch(
                    "job_request_images",
                    queryset=JobRequestImage.objects.order_by("created_at"),
                )
            )
            .order_by("-created_at")
        )


# (Decorator is on the class: spectacular reads the post handler, not create().)
@extend_schema(
    tags=["Jobs"],
    summary="Add an image to a pending job (owner)",
    description="multipart/form-data. Limited to a maximum number of images per job.",
    parameters=[JOB_ID],
    request=JobRequestImageSerializer,
    responses={
        201: JobRequestImageSerializer,
        400: OpenApiResponse(
            description=(
                "Validation error, image limit reached, or the job is not pending."
                + STATE_ERROR_NOTE
            )
        ),
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: JOB_NOT_FOUND,
        429: THROTTLED,
    },
)
class JobRequestImageCreateView(JobRequestMixin, generics.CreateAPIView):
    serializer_class = JobRequestImageSerializer
    permission_classes = [IsCustomer]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_images"

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        job = self.get_locked_job()

        self.check_job_owner(job)
        self.ensure_job_is_pending(job)

        current_image_count = job.job_request_images.count()

        if current_image_count >= MAX_JOB_REQUEST_IMAGES:
            return Response(
                {
                    "detail": (
                        f"Maximum of {MAX_JOB_REQUEST_IMAGES} "
                        "images allowed for this job."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(
            data=request.data,
            context={"job": job},
        )
        serializer.is_valid(raise_exception=True)

        serializer.save(job=job)

        logger.info(
            "Job image added user_id=%s job_id=%s image_id=%s",
            request.user.pk,
            job.pk,
            serializer.instance.pk,
        )

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED,
        )


class JobRequestImageDeleteView(JobRequestMixin, APIView):
    permission_classes = [IsCustomer]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_images"

    http_method_names = ["delete"]

    @extend_schema(
        tags=["Jobs"],
        summary="Delete an image from a pending job (owner)",
        parameters=[IMAGE_ID],
        request=None,
        responses={
            204: OpenApiResponse(description="Image deleted successfully."),
            400: BAD_STATE,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OpenApiResponse(description="Image not found."),
            429: THROTTLED,
        },
    )
    def delete(self, request, *args, **kwargs):
        image = get_object_or_404(
            JobRequestImage.objects.select_related(
                "job",
                "job__customer",
                "job__customer__user",
            ),
            pk=kwargs["pk"],
        )

        job = image.job

        self.check_job_owner(job)
        self.ensure_job_is_pending(job)

        image.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    get=extend_schema(
        tags=["Offers"],
        summary="List offers on a job (job owner)",
        description="The offers made on this job, for the job's owner. Paginated.",
        parameters=[JOB_ID],  # _path_uuid("id", "Job ID.")
        responses={
            200: JobRequestOfferSerializer,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    ),
    post=extend_schema(
        tags=["Offers"],
        summary="Make an offer on a job (verified providers)",
        description="Re-offering after withdrawing reuses the withdrawn offer.",
        parameters=[JOB_ID],
        request=JobRequestOfferSerializer,
        responses={
            201: JobRequestOfferSerializer,
            400: OpenApiResponse(
                description=(
                    "Validation error, job not accepting offers, deadline passed, "
                    "or an offer already exists." + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    ),
)
class JobOfferView(JobRequestMixin, generics.ListCreateAPIView):
    """
    /jobs/<id>/offers/

    GET:  the job's owner (customer) lists the offers on their job.
    POST: a verified provider makes an offer on the job.
    """

    serializer_class = JobRequestOfferSerializer
    throttle_scope = "job_offers"

    # Role checks live here. Ownership ("is this YOUR job?") is checked in
    # get_queryset via check_job_owner.
    # If admins should also see offers on any job, use
    # (IsCustomer | IsAdminUser)() for GET and let check_job_owner allow staff.
    def get_permissions(self):
        if self.request.method == "GET":
            return [IsCustomer()]
        return [IsVerifiedProvider()]

    def get_throttles(self):
        if self.request.method == "GET":
            return [UserRateThrottle()]
        return [ScopedRateThrottle()]

    def get_queryset(self):
        # drf-spectacular introspects views without a real request.
        if getattr(self, "swagger_fake_view", False):
            return JobRequestOffer.objects.none()

        job = self.get_job()
        # Raises 403 if the requesting customer doesn't own this job.
        self.check_job_owner(job)

        logger.debug(
            "Listing offers customer_id=%s job_id=%s",
            self.request.user.pk,
            job.pk,
        )

        return (
            JobRequestOffer.objects.filter(job=job)
            .select_related("provider", "job__customer")
            .order_by("-created_at")
        )

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        # Lock the job row so concurrent offers/accepts can't race.
        job = self.get_locked_job()
        provider = request.user.provider_profile

        try:
            self.ensure_job_is_pending_or_open(
                job, "This job is no longer accepting offers."
            )
        except ValidationError:
            logger.warning(
                "Offer rejected, job not accepting offers provider_id=%s job_id=%s job_status=%s",
                provider.pk,
                job.pk,
                job.status,
            )
            raise

        if job.deadline is not None and job.deadline <= timezone.now():
            logger.warning(
                "Offer rejected, deadline passed provider_id=%s job_id=%s deadline=%s",
                provider.pk,
                job.pk,
                job.deadline,
            )
            raise ValidationError({"detail": "This job's deadline has passed."})

        # Lock any existing offer from this provider (one offer per provider per job).
        existing = (
            JobRequestOffer.objects.select_for_update(of=("self",))
            .filter(job=job, provider=provider)
            .first()
        )
        reoffer = existing is not None and existing.status == JobOfferStatus.WITHDRAWN

        if existing is None:
            # First offer from this provider on this job.
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            offer = serializer.save(job=job, provider=provider)
            data = serializer.data
        elif reoffer:
            # Re-offer: reuse the withdrawn row (the unique constraint allows
            # only one offer per provider per job).
            existing.status = JobOfferStatus.PENDING
            # A signal moves the job to OPEN.
            existing.save(update_fields=["status", "updated_at"])
            offer = existing
            data = self.get_serializer(existing).data
        else:
            logger.warning(
                "Offer rejected, already exists provider_id=%s job_id=%s offer_id=%s offer_status=%s",
                provider.pk,
                job.pk,
                existing.pk,
                existing.status,
            )
            return Response(
                {"detail": "You have already submitted an offer for this job."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Notify only after the transaction commits, so a rollback sends nothing.
        transaction.on_commit(
            lambda: create_job_new_offer_notification(user=job.customer.user, job=job)
        )

        logger.info(
            "Offer submitted provider_id=%s job_id=%s offer_id=%s reoffer=%s",
            provider.pk,
            job.pk,
            offer.pk,
            reoffer,
        )

        return Response(data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    get=extend_schema(
        tags=["Offers"],
        summary="List my offers (provider)",
        description=(
            "The verified provider's own offers across all jobs, each with a "
            "job card (title, points, category, area, thumbnail, deadline). "
            "Order: pending, accepted, rejected, withdrawn; newest first within "
            "each. Filter with `status`. `ordering`: `created_at` (prefix with "
            "`-` for descending), which replaces the default order. Paginated."
        ),
        responses={
            200: ProviderOfferListSerializer,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            429: THROTTLED,
        },
    ),
)
class ProviderOfferListView(generics.ListAPIView):
    serializer_class = ProviderOfferListSerializer
    permission_classes = [IsVerifiedProvider]
    throttle_classes = [UserRateThrottle]
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["status"]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return JobRequestOffer.objects.none()

        provider = self.request.user.provider_profile
        return (
            JobRequestOffer.objects.filter(provider=provider)
            .select_related("job__category", "job__primary_location")
            .prefetch_related(
                Prefetch(
                    "job__job_request_images",
                    queryset=JobRequestImage.objects.order_by("created_at"),
                )
            )
            .annotate(
                status_rank=Case(
                    When(status=JobOfferStatus.PENDING, then=0),
                    When(status=JobOfferStatus.ACCEPTED, then=1),
                    When(status=JobOfferStatus.REJECTED, then=2),
                    default=3,
                    output_field=IntegerField(),
                )
            )
            .order_by("status_rank", "-created_at")
        )


class JobOfferAcceptView(JobRequestMixin, ProviderMixin, APIView):
    permission_classes = [IsCustomer]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_offer_actions"

    @extend_schema(
        tags=["Offers"],
        summary="Accept an offer (job owner)",
        description=(
            "No request body. Moves the job to in-progress and rejects all other "
            "pending offers."
        ),
        parameters=[OFFER_ID],
        request=None,
        responses={
            200: _detail("Offer accepted."),
            400: OpenApiResponse(
                description=(
                    (
                        "Job not open, offer already processed, or the job's deadline "
                        "has passed."
                    )
                    + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OFFER_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        initial_offer = get_object_or_404(
            JobRequestOffer.objects.only("pk", "job_id"),
            pk=self.kwargs["pk"],
        )

        job = get_object_or_404(
            JobRequest.objects.select_for_update(of=("self",)).select_related(
                "customer__user"
            ),
            pk=initial_offer.job_id,
        )
        offer = get_object_or_404(
            JobRequestOffer.objects.select_for_update(of=("self",)).select_related(
                "provider__user"
            ),
            pk=self.kwargs["pk"],
            job=job,
        )

        self.check_job_owner(job)
        self.ensure_job_is_open(job, "Offers can only be managed while the job is open")
        self.ensure_offer_is_pending(offer, "This offer has already been processed.")

        if job.deadline is not None and job.deadline <= timezone.now():
            raise ValidationError({"detail": "This job's deadline has passed."})

        # Offers about to be rejected (captured BEFORE the update).
        other_offers = list(
            JobRequestOffer.objects.select_related("provider__user")
            .filter(job=job, status=JobOfferStatus.PENDING)
            .exclude(pk=offer.pk)
        )

        offer.status = JobOfferStatus.ACCEPTED
        offer.save(update_fields=["status", "updated_at"])

        JobRequestOffer.objects.filter(pk__in=[o.pk for o in other_offers]).update(
            status=JobOfferStatus.REJECTED
        )

        job.status = JobRequestStatus.IN_PROGRESS
        job.save(update_fields=["status", "updated_at"])

        transaction.on_commit(
            lambda: create_job_offer_accepted_notification(
                user=offer.provider.user, job=job
            )
        )

        for rejected in other_offers:
            transaction.on_commit(
                lambda user=rejected.provider.user: create_job_offer_rejected_notification(
                    user=user, job=job
                )
            )

        logger.info(
            "Offer accepted user_id=%s job_id=%s offer_id=%s others_rejected=%s",
            request.user.pk,
            job.pk,
            offer.pk,
            len(other_offers),
        )

        return Response({"detail": "Offer accepted."}, status=status.HTTP_200_OK)


class JobOfferRejectView(JobRequestMixin, ProviderMixin, APIView):
    permission_classes = [IsCustomer]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_offer_actions"

    @extend_schema(
        tags=["Offers"],
        summary="Reject an offer (job owner)",
        description="No request body. The job returns to pending if no offers are left.",
        parameters=[OFFER_ID],
        request=None,
        responses={
            200: _detail("Offer rejected."),
            400: BAD_STATE,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OFFER_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        initial_offer = get_object_or_404(
            JobRequestOffer.objects.only("pk", "job_id"),
            pk=self.kwargs["pk"],
        )

        job = get_object_or_404(
            JobRequest.objects.select_for_update(of=("self",)).select_related(
                "customer__user"
            ),
            pk=initial_offer.job_id,
        )
        offer = get_object_or_404(
            JobRequestOffer.objects.select_for_update(of=("self",)).select_related(
                "provider__user"
            ),
            pk=self.kwargs["pk"],
            job=job,
        )

        self.check_job_owner(job)
        self.ensure_job_is_open(
            job, "You can only reject offers while the job is open."
        )
        self.ensure_offer_is_pending(offer, "This offer has already been processed.")

        offer.status = JobOfferStatus.REJECTED
        offer.save(
            update_fields=["status", "updated_at"]
        )  # the update_job_status_on_offer_change signal moves the job to PENDING if none are left

        transaction.on_commit(
            lambda: create_job_offer_rejected_notification(
                user=offer.provider.user, job=job
            )
        )

        logger.info(
            "Offer rejected user_id=%s job_id=%s offer_id=%s",
            request.user.pk,
            job.pk,
            offer.pk,
        )

        return Response({"detail": "Offer rejected."}, status=status.HTTP_200_OK)


class JobOfferWithdrawView(ProviderMixin, JobRequestMixin, APIView):
    permission_classes = [IsVerifiedProvider]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_offer_actions"

    @extend_schema(
        tags=["Offers"],
        summary="Withdraw my offer (provider)",
        description="No request body. Only pending offers on open jobs can be withdrawn.",
        parameters=[OFFER_ID],
        request=None,
        responses={
            200: _detail("Offer withdrawn."),
            400: BAD_STATE,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OFFER_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        initial_offer = get_object_or_404(
            JobRequestOffer.objects.only("pk", "job_id"),
            pk=self.kwargs["pk"],
        )

        # Lock order everywhere: job first, then offer.
        job = get_object_or_404(
            JobRequest.objects.select_for_update(of=("self",)),
            pk=initial_offer.job_id,
        )
        offer = get_object_or_404(
            JobRequestOffer.objects.select_for_update(of=("self",)).select_related(
                "provider__user"
            ),
            pk=self.kwargs["pk"],
            job=job,
        )

        self.check_offer_owner(offer)
        self.ensure_job_is_open(job, "You can only withdraw offers from open jobs.")
        self.ensure_offer_is_pending(offer, "Only pending offers can be withdrawn.")

        # The post_save signal moves the job back to PENDING if this was the last pending offer.
        offer.status = JobOfferStatus.WITHDRAWN
        offer.save(update_fields=["status", "updated_at"])

        logger.info(
            "Offer withdrawn user_id=%s job_id=%s offer_id=%s",
            request.user.pk,
            job.pk,
            offer.pk,
        )

        return Response({"detail": "Offer withdrawn."}, status=status.HTTP_200_OK)


@extend_schema(
    tags=["Jobs"],
    summary="Upload completion images (accepted provider)",
    description=(
        "multipart/form-data with one or more `images`. Only while the job is in "
        "progress. Limited to a maximum number of completion images per job."
    ),
    parameters=[JOB_ID],
    request=JobCompletionImageSerializer,
    responses={
        201: _detail("N completion image(s) uploaded successfully."),
        400: OpenApiResponse(
            description=(
                "No images, too many images, invalid image, or the job is not in progress."
                + STATE_ERROR_NOTE
            )
        ),
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: JOB_NOT_FOUND,
        429: THROTTLED,
    },
)
class JobCompletionImageCreateView(
    JobRequestMixin, ProviderMixin, generics.CreateAPIView
):
    serializer_class = JobCompletionImageSerializer
    permission_classes = [IsVerifiedProvider]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_images"

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        job = self.get_job()

        self.ensure_job_is_in_progress(
            job,
            "Completion images can only be uploaded while the job is in progress.",
        )

        offer = self.check_accepted_provider(job)

        images = request.FILES.getlist("images")

        if not images:
            return Response(
                {"images": "At least one image is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_count = job.job_completion_images.count()

        if existing_count + len(images) > MAX_JOB_COMPLETION_IMAGES:
            remaining = MAX_JOB_COMPLETION_IMAGES - existing_count

            return Response(
                {
                    "images": (
                        f"You can upload a maximum of {MAX_JOB_COMPLETION_IMAGES} "
                        f"completion images per job. "
                        f"You can upload {max(remaining, 0)} more."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data={"images": images})
        serializer.is_valid(raise_exception=True)

        JobCompletionImage.objects.bulk_create(
            [
                JobCompletionImage(
                    job=job,
                    provider=offer.provider,
                    image=image,
                )
                for image in serializer.validated_data["images"]
            ]
        )

        logger.info(
            "Completion images uploaded user_id=%s job_id=%s count=%s",
            request.user.pk,
            job.pk,
            len(images),
        )

        return Response(
            {"detail": f"{len(images)} completion image(s) uploaded successfully."},
            status=status.HTTP_201_CREATED,
        )


class JobRequestCompletionView(JobRequestMixin, ProviderMixin, APIView):
    permission_classes = [IsVerifiedProvider]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_completion"

    @extend_schema(
        tags=["Jobs"],
        summary="Request completion confirmation (accepted provider)",
        description=(
            "No request body. Requires at least one completion image and a job that "
            "is in progress and not past its deadline. Also marks the job as "
            "started if the provider never did."
        ),
        parameters=[JOB_ID],
        request=None,
        responses={
            200: _detail("Completion request sent successfully."),
            400: OpenApiResponse(
                description=(
                    (
                        "Job not in progress, no completion image uploaded, or the "
                        "deadline has passed."
                    )
                    + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        job = self.get_locked_job()

        self.ensure_job_is_in_progress(
            job, "Only the jobs in progress can request completion"
        )
        self.check_accepted_provider(job)

        # After the deadline, expire_job moves in-progress jobs to disputed.
        # Block late submissions so a provider can't skip that review.
        if job.deadline is not None and job.deadline <= timezone.now():
            raise ValidationError(
                {
                    "detail": "The deadline has passed. This job will be settled automatically."
                }
            )

        # Ensure that at least one completion image has been uploaded before allowing the provider to request completion.
        if not job.job_completion_images.exists():
            return Response(
                {
                    "detail": (
                        "Upload at least one completion image "
                        "before requesting completion."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        job.status = JobRequestStatus.AWAITING_CONFIRMATION
        job.completion_requested_at = timezone.now()
        update_fields = ["status", "completion_requested_at", "updated_at"]
        if job.started_at is None:
            job.started_at = timezone.now()
            update_fields.append("started_at")
        job.save(update_fields=update_fields)

        # Notify job owner of a completion request
        transaction.on_commit(
            lambda: create_job_completion_request_notification(
                user=job.customer.user,
                job=job,
            )
        )

        logger.info(
            "Completion requested user_id=%s job_id=%s", request.user.pk, job.pk
        )

        return Response(
            {"detail": ("Completion request sent successfully.")},
            status=status.HTTP_200_OK,
        )


class JobStartView(JobRequestMixin, ProviderMixin, APIView):
    permission_classes = [IsVerifiedProvider]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_progress"

    @extend_schema(
        tags=["Jobs"],
        summary="Mark a job as started (accepted provider)",
        description=(
            "No request body. Records when work began. Only while the job is in "
            "progress and before its deadline, and only once. The timestamp is shown "
            "to admins as evidence if the job is later disputed."
        ),
        parameters=[JOB_ID],
        request=None,
        responses={
            200: JobStartedResponseSerializer,
            400: OpenApiResponse(
                description=(
                    "The job is not in progress, was already marked as started, "
                    'or the deadline has passed (e.g. {"detail": "..."}).'
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_OR_PROVIDER_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        job = self.get_locked_job()
        self.check_accepted_provider(job)

        if job.status != JobRequestStatus.IN_PROGRESS:
            raise ValidationError({"detail": "Only jobs in progress can be started."})
        if job.started_at is not None:
            raise ValidationError({"detail": "This job is already marked as started."})
        self.ensure_deadline_not_passed(job)

        job.started_at = timezone.now()
        job.save(update_fields=["started_at", "updated_at"])

        logger.info("Job started user_id=%s job_id=%s", request.user.pk, job.pk)

        return Response(
            {"detail": "Job marked as started.", "started_at": job.started_at},
            status=status.HTTP_200_OK,
        )


# (Decorator is on the class: spectacular reads the post handler, not create().)
@extend_schema(
    tags=["Jobs"],
    summary="Post a progress update (accepted provider)",
    description=(
        "multipart/form-data or JSON with a `note` and/or an `image` (at least one). "
        "Only while the job is in progress and before its deadline, up to a maximum "
        "number of updates per job. Also marks the job as started if it wasn't "
        "already. Updates are shown to the customer and to admins as evidence."
    ),
    parameters=[JOB_ID],
    request=JobProgressUpdateSerializer,
    responses={
        201: JobProgressUpdateSerializer,
        400: OpenApiResponse(
            description=(
                "Validation error (no note or image), the job is not in progress, "
                "the deadline has passed, or the update limit was reached."
            )
        ),
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: JOB_OR_PROVIDER_NOT_FOUND,
        429: THROTTLED,
    },
)
class JobProgressUpdateCreateView(
    JobRequestMixin, ProviderMixin, generics.CreateAPIView
):
    serializer_class = JobProgressUpdateSerializer
    permission_classes = [IsVerifiedProvider]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_progress"

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        job = self.get_locked_job()
        offer = self.check_accepted_provider(job)

        if job.status != JobRequestStatus.IN_PROGRESS:
            raise ValidationError(
                {"detail": "Progress can only be posted while the job is in progress."}
            )
        self.ensure_deadline_not_passed(job)

        if job.job_progress_updates.count() >= MAX_JOB_PROGRESS_UPDATES:
            raise ValidationError(
                {
                    "detail": (
                        f"Maximum of {MAX_JOB_PROGRESS_UPDATES} progress updates "
                        "allowed for this job."
                    )
                }
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(job=job, provider=offer.provider)

        # Posting progress implies the work has begun.
        if job.started_at is None:
            job.started_at = timezone.now()
            job.save(update_fields=["started_at", "updated_at"])

        logger.info(
            "Progress update posted user_id=%s job_id=%s update_id=%s",
            request.user.pk,
            job.pk,
            serializer.instance.pk,
        )

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class JobConfirmCompletionView(JobRequestMixin, APIView):
    permission_classes = [IsCustomer]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_completion"

    @extend_schema(
        tags=["Jobs"],
        summary="Confirm completion and rate the provider (job owner)",
        description=(
            "Records the optional rating, updates the provider's rating statistics "
            "(if rated) and releases payment to the provider."
        ),
        parameters=[JOB_ID],
        request=JobConfirmCompletionSerializer,
        responses={
            200: JobCompletionConfirmedResponseSerializer,
            400: OpenApiResponse(
                description=(
                    "Validation error, or the job is not awaiting confirmation."
                    + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: JOB_NOT_FOUND,
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        job = self.get_locked_job()

        self.check_job_owner(job)
        self.ensure_job_is_awaiting_confirmation(
            job, "Only the jobs awaiting completion can be completed"
        )

        serializer = JobConfirmCompletionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rating_value = serializer.validated_data.get("rating")  # may be None
        comment = serializer.validated_data.get("comment", "")

        offer = get_object_or_404(
            JobRequestOffer.objects.select_related("provider__user"),
            job=job,
            status=JobOfferStatus.ACCEPTED,
        )

        if rating_value is not None:
            provider = create_provider_rating(
                job, offer.provider_id, rating_value, comment
            )
        else:
            provider = offer.provider

        # Always count the completed job, rated or not.
        ProviderProfile.objects.filter(pk=provider.pk).update(
            completed_jobs=F("completed_jobs") + 1,
            updated_at=timezone.now(),
        )

        # JobRequest.save() sets completed_at when the status becomes COMPLETED.
        job.status = JobRequestStatus.COMPLETED
        job.save(update_fields=["status", "completed_at", "updated_at"])

        pay_provider(job, offer)

        # Notify provider of completed job
        transaction.on_commit(
            lambda: create_job_completion_approved_notification(
                user=provider.user,
                job=job,
            )
        )

        # The rating comment text is intentionally not logged.
        logger.info(
            "Job completed and paid user_id=%s job_id=%s provider_id=%s rating=%s",
            request.user.pk,
            job.pk,
            provider.pk,
            rating_value,
        )

        return Response(
            {
                "detail": "Job completed successfully.",
                "rating": rating_value,
                "comment": comment if rating_value is not None else "",
                "provider_average_rating": float(provider.average_rating or 0),
                "provider_ratings_count": provider.ratings_count,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    tags=["Ratings"],
    summary="Rate the provider after completion or dispute resolution (job owner)",
    description=(
        "Allowed once the job is completed, or after an admin resolved its dispute "
        "(refund, partial pay or release). One rating per job."
    ),
    parameters=[JOB_ID],
    request=JobRatingSerializer,
    responses={
        201: JobCompletionConfirmedResponseSerializer,
        400: OpenApiResponse(
            description="Validation error, job not rateable yet, or already rated."
            + STATE_ERROR_NOTE
        ),
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: JOB_NOT_FOUND,
        429: THROTTLED,
    },
)
class JobRatingCreateView(JobRequestMixin, APIView):
    permission_classes = [IsCustomer]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "job_completion"

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        job = self.get_locked_job()
        self.check_job_owner(job)

        if not job.is_ratable():
            raise ValidationError(
                "You can only rate after the job is completed or its dispute is resolved."
            )
        if ProviderRating.objects.filter(job=job).exists():
            raise ValidationError({"detail": "You have already rated this job."})

        serializer = JobRatingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rating_value = serializer.validated_data["rating"]
        comment = serializer.validated_data.get("comment", "")

        offer = get_object_or_404(
            JobRequestOffer, job=job, status=JobOfferStatus.ACCEPTED
        )
        provider = create_provider_rating(job, offer.provider_id, rating_value, comment)

        logger.info(
            "Job rated user_id=%s job_id=%s provider_id=%s rating=%s",
            request.user.pk,
            job.pk,
            provider.pk,
            rating_value,
        )
        return Response(
            {
                "detail": "Rating submitted.",
                "rating": rating_value,
                "comment": comment,
                "provider_average_rating": float(provider.average_rating),
                "provider_ratings_count": provider.ratings_count,
            },
            status=status.HTTP_201_CREATED,
        )


@extend_schema(
    tags=["Ratings"],
    summary="List ratings with comments left for me (provider)",
    description="Visible ratings that have a comment. Paginated.",
    responses={200: ProviderRatingSerializer, 401: UNAUTHORIZED, 403: NOT_ALLOWED},
)
class MyRatingsListView(generics.ListAPIView):
    """Comments left for the logged-in provider."""

    serializer_class = ProviderRatingSerializer
    permission_classes = [IsProvider]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProviderRating.objects.none()
        return ProviderRating.objects.filter(
            provider=self.request.user.provider_profile, is_visible=True
        ).exclude(comment="")


@extend_schema(
    tags=["Ratings"],
    summary="List ratings with comments for a provider",
    description="Visible ratings that have a comment. Paginated.",
    parameters=[PROVIDER_ID],
    responses={200: ProviderRatingSerializer, 401: UNAUTHORIZED},
)
class ProviderRatingsPublicListView(generics.ListAPIView):
    """Comments left for a given provider, for customers browsing."""

    serializer_class = ProviderRatingSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProviderRating.objects.none()
        return ProviderRating.objects.filter(
            provider_id=self.kwargs["provider_id"], is_visible=True
        ).exclude(comment="")


@extend_schema(
    tags=["Disputes"],
    summary="Open a dispute on a job (job owner)",
    description=(
        "While the job is in progress, or awaiting confirmation and before the "
        "review window closes. `customer_reason` is required. Moves the job to disputed and "
        "notifies the provider and admins. The job's points stay held until an "
        "admin resolves the dispute."
    ),
    parameters=[JOB_ID],
    request=JobDisputeSerializer,
    responses={
        201: JobDisputeSerializer,
        400: OpenApiResponse(
            description=(
                "Validation error (e.g. missing reason), the job is not in "
                "progress or awaiting confirmation, the review window closed while "
                "awaiting confirmation, or a dispute already exists." + STATE_ERROR_NOTE
            )
        ),
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: JOB_NOT_FOUND,
        429: THROTTLED,
    },
)
class JobDisputeCreateView(JobRequestMixin, generics.CreateAPIView):
    serializer_class = JobDisputeSerializer
    permission_classes = [IsCustomer]
    http_method_names = ["post"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "disputes"

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        job = self.get_locked_job()

        self.check_job_owner(job)
        self.ensure_job_is_awaiting_confirmation_or_in_progress(
            job,
            "Only jobs that are in progress or awaiting confirmation can be disputed.",
        )

        # The deadline only blocks disputes after the review window.
        if (
            job.status == JobRequestStatus.AWAITING_CONFIRMATION
            and job.auto_release_at is not None
            and job.auto_release_at <= timezone.now()
        ):
            return Response(
                {
                    "detail": "The review period has ended. This job will be settled automatically."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        accepted_offer = get_object_or_404(
            JobRequestOffer.objects.select_related("provider__user"),
            job=job,
            status=JobOfferStatus.ACCEPTED,
        )

        if JobDispute.objects.filter(job=job).exists():
            return Response(
                {"detail": "A dispute already exists for this job."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(job=job, source=DisputeSource.CUSTOMER)

        job.status = JobRequestStatus.DISPUTED
        job.save(update_fields=["status", "updated_at"])

        # Notify the provider and admins after the transaction commits.
        notify_dispute_opened(job, accepted_offer.provider.user)

        logger.info(
            "Dispute opened user_id=%s job_id=%s dispute_id=%s",
            request.user.pk,
            job.pk,
            serializer.instance.pk,
        )

        return Response(serializer.data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    get=extend_schema(
        tags=["Disputes"],
        summary="List disputes",
        description=(
            "Admins see all disputes. Customers see disputes on their own jobs. "
            "Providers see disputes on jobs they were accepted for. Open one with "
            "`GET /api/v1/jobs/disputes/{id}/`. An open dispute has `decision` null. "
            "`provider_percentage` is set only for `partial_pay`. Filters: "
            "`source`, `decision`, `is_resolved`, `provider_responded`, `job` "
            "(job id), `created_after`, `created_before` (ISO 8601). `search` "
            "matches the job title. `ordering`: `created_at`, `resolved_at` "
            "(prefix with `-` for descending). Newest first by default. Paginated."
        ),
        responses={
            200: JobDisputeListSerializer,
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            429: THROTTLED,
        },
    )
)
class JobDisputeListView(generics.ListAPIView):
    serializer_class = JobDisputeListSerializer
    permission_classes = [IsCustomer | IsProvider | IsAdminUser]
    throttle_classes = [UserRateThrottle]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = JobDisputeFilter
    search_fields = ["job__title"]
    ordering_fields = ["created_at", "resolved_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return JobDispute.objects.none()

        user = self.request.user
        qs = JobDispute.objects.select_related(
            "job", "job__customer__user"
        ).prefetch_related(
            Prefetch(
                "job__job_offers",
                queryset=JobRequestOffer.objects.filter(
                    status=JobOfferStatus.ACCEPTED
                ).select_related("provider"),
                to_attr="accepted_offers",
            )
        )

        role = get_user_role(user)
        if role == "staff":
            return qs
        if role == "customer":
            return qs.filter(job__customer=user.customer_profile)
        if role == "provider":
            return qs.filter(
                job__job_offers__provider=user.provider_profile,
                job__job_offers__status=JobOfferStatus.ACCEPTED,
            )
        return qs.none()


@extend_schema(
    tags=["Disputes"],
    summary="Get a dispute (job owner, accepted provider or admin)",
    description=(
        "Customers can only read disputes on their own jobs. Providers can only "
        "read disputes on jobs they were accepted for. Includes the customer's "
        "reason (or the system reason if opened at the deadline), the provider's "
        "response, and the admin's decision once resolved."
        "`decision` is null until an admin resolves the dispute."
        "`provider_percentage` is set only for `partial_pay`."
    ),
    parameters=[DISPUTE_ID],
    responses={
        200: JobDisputeSerializer,
        401: UNAUTHORIZED,
        403: NOT_ALLOWED,
        404: OpenApiResponse(
            description="Dispute not found, or (for providers) its job has no accepted provider."
        ),
        429: THROTTLED,
    },
)
class JobDisputeDetailView(JobRequestMixin, ProviderMixin, generics.RetrieveAPIView):
    serializer_class = JobDisputeSerializer
    permission_classes = [IsCustomer | IsProvider | IsAdminUser]
    throttle_classes = [UserRateThrottle]
    queryset = JobDispute.objects.select_related(
        "job",
        "job__customer",
        "job__customer__user",
    )

    def get_object(self):
        dispute = super().get_object()
        user = self.request.user

        if user.is_staff:
            return dispute

        if hasattr(user, "customer_profile"):
            self.check_dispute_owner(dispute)
        else:
            self.check_accepted_provider(dispute.job)

        return dispute


class ProviderRespondDisputeView(
    JobRequestMixin, ProviderMixin, generics.UpdateAPIView
):
    serializer_class = ProviderDisputeResponseSerializer
    permission_classes = [IsVerifiedProvider]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "disputes"

    def get_queryset(self):
        return JobDispute.objects.select_for_update(of=("self", "job")).select_related(
            "job"
        )

    @extend_schema(
        tags=["Disputes"],
        summary="Respond to a dispute (accepted provider)",
        description=(
            "Gives the provider's side of an unresolved dispute. One response per "
            "dispute. Admins are notified. Only the provider accepted for the "
            "job can respond."
        ),
        parameters=[DISPUTE_ID],
        request=ProviderDisputeResponseSerializer,
        responses={
            200: ProviderDisputeResponseSerializer,
            400: OpenApiResponse(
                description=(
                    "Validation error (missing response), the dispute is already "
                    "resolved, the job is not disputed, or you already responded."
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OpenApiResponse(
                description="Dispute not found, or its job has no accepted provider."
            ),
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        dispute = self.get_object()
        job = dispute.job

        self.check_accepted_provider(job)
        if dispute.decision:
            raise ValidationError({"detail": "This dispute has already been resolved."})
        if job.status != JobRequestStatus.DISPUTED:
            raise ValidationError({"detail": "This job is not in a disputed state."})
        if dispute.provider_response:
            raise ValidationError(
                {"detail": "You have already responded to this dispute."}
            )

        serializer = self.get_serializer(dispute, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(provider_responded_at=timezone.now())

        admin_users = list(User.objects.filter(role=UserRole.ADMIN, is_active=True))
        for admin in admin_users:
            transaction.on_commit(
                lambda user=admin: create_dispute_response_admin_notification(
                    user=user, job=job
                )
            )

        logger.info(
            "Dispute response submitted user_id=%s dispute_id=%s job_id=%s",
            request.user.pk,
            dispute.pk,
            job.pk,
        )

        return Response(serializer.data, status=status.HTTP_200_OK)


class AdminResolveDisputeView(JobRequestMixin, generics.UpdateAPIView):
    serializer_class = AdminJobDisputeSerializer
    permission_classes = [IsAdminUser]
    http_method_names = ["patch"]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "disputes"

    def get_queryset(self):
        return JobDispute.objects.select_for_update(of=("self", "job")).select_related(
            "job", "job__customer__user"
        )

    @extend_schema(
        tags=["Disputes"],
        summary="Resolve a dispute (admin)",
        description=(
            "`decision` is required. `refund_points` cancels the job and refunds "
            "the customer in full. `release_points` completes the job and pays the "
            "provider in full. `partial_pay` cancels the job, pays the provider "
            "`provider_percentage`% of the job points (1-99, before the platform "
            "fee) and refunds the rest to the customer. `provider_percentage` is "
            "required with `partial_pay` and rejected with any other decision. "
            "Works for disputes opened by the customer and for those opened "
            "automatically at the deadline."
        ),
        parameters=[DISPUTE_ID],
        request=AdminJobDisputeSerializer,
        responses={
            200: AdminJobDisputeSerializer,
            400: OpenApiResponse(
                description=(
                    "Validation error, missing/invalid decision, missing or "
                    "misplaced `provider_percentage`, dispute already resolved, "
                    "or the job is not disputed." + STATE_ERROR_NOTE
                )
            ),
            401: UNAUTHORIZED,
            403: NOT_ALLOWED,
            404: OpenApiResponse(description="Dispute not found."),
            429: THROTTLED,
        },
    )
    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        dispute = self.get_object()
        self.ensure_dispute_is_unresolved(dispute)

        job = dispute.job
        if job.status != JobRequestStatus.DISPUTED:
            raise ValidationError({"detail": "This job is not in a disputed state."})

        serializer = self.get_serializer(dispute, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        decision = serializer.validated_data.get("decision")
        if decision not in (
            JobDisputeDecision.REFUND_POINTS,
            JobDisputeDecision.RELEASE_POINTS,
            JobDisputeDecision.PARTIAL_PAY,
        ):
            raise ValidationError({"decision": "A valid decision is required."})

        offer = get_object_or_404(
            JobRequestOffer.objects.select_related("provider__user"),
            job=job,
            status=JobOfferStatus.ACCEPTED,
        )

        dispute = serializer.save(resolved_by=request.user)

        customer_user = job.customer.user
        provider_user = offer.provider.user

        if decision == JobDisputeDecision.REFUND_POINTS:
            job.status = JobRequestStatus.CANCELLED
            release_reserved_points(job, transaction_type=TransactionType.REFUND)

            transaction.on_commit(
                lambda: create_dispute_refunded_customer_notification(
                    user=customer_user, job=job
                )
            )
            transaction.on_commit(
                lambda: create_dispute_cancelled_provider_notification(
                    user=provider_user, job=job
                )
            )

        elif decision == JobDisputeDecision.PARTIAL_PAY:
            percentage = dispute.provider_percentage  # validated by the serializer
            pay_provider_partial(job, offer, percentage)
            job.status = JobRequestStatus.CANCELLED  # partial work: job is closed
            # completed_jobs is intentionally NOT incremented.

            transaction.on_commit(
                lambda: create_dispute_partial_customer_notification(
                    user=customer_user, job=job, percentage=percentage
                )
            )
            transaction.on_commit(
                lambda: create_dispute_partial_provider_notification(
                    user=provider_user, job=job, percentage=percentage
                )
            )

        else:  # RELEASE_POINTS
            job.status = JobRequestStatus.COMPLETED
            job.completed_at = timezone.now()

            pay_provider(job, offer)

            offer.provider.completed_jobs = F("completed_jobs") + 1
            offer.provider.save(update_fields=["completed_jobs", "updated_at"])
            # Call offer.provider.refresh_from_db(fields=["completed_jobs"]) first,
            # if you need the value of completed_jobs immediately after saving.

            transaction.on_commit(
                lambda: create_dispute_released_customer_notification(
                    user=customer_user, job=job
                )
            )
            transaction.on_commit(
                lambda: create_dispute_released_provider_notification(
                    user=provider_user, job=job
                )
            )

        job.save(update_fields=["status", "completed_at", "updated_at"])

        logger.info(
            "Dispute resolved admin_id=%s dispute_id=%s job_id=%s decision=%s",
            request.user.pk,
            dispute.pk,
            job.pk,
            decision,
        )

        return Response(serializer.data, status=status.HTTP_200_OK)
