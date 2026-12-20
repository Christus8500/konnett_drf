from rest_framework import serializers

from apps.services.models import Category, Service


# Serializer for the Category model, used to serialize and deserialize category data.
class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug", "requires_secondary_location"]
        read_only_fields = ["id", "slug"]


# Serializer for the Service model, used to serialize and deserialize service data.
class ServiceReadSerializer(serializers.ModelSerializer):
    class InlineCategorySerializer(serializers.ModelSerializer):
        class Meta:
            model = Category
            fields = ["id", "name"]
            read_only_fields = ["id"]

    provider_id = serializers.UUIDField(source="provider.id", read_only=True)
    provider_name = serializers.CharField(source="provider.full_name", read_only=True)
    provider_image = serializers.ImageField(
        source="provider.profile_image", read_only=True
    )
    provider_business_name = serializers.CharField(
        source="provider.business_name",
        read_only=True,
        help_text="May be empty. Fall back to provider_name.",
    )
    provider_average_rating = serializers.DecimalField(
        source="provider.average_rating",
        max_digits=3,
        decimal_places=2,
        coerce_to_string=False,
        read_only=True,
        help_text="0 to 5. A JSON number, not a string.",
    )
    provider_ratings_count = serializers.IntegerField(
        source="provider.ratings_count", read_only=True
    )
    provider_is_verified = serializers.BooleanField(
        source="provider.is_verified", read_only=True
    )

    category = InlineCategorySerializer(read_only=True)

    class Meta:
        model = Service
        fields = [
            "id",
            "provider_id",
            "provider_name",
            "provider_image",
            "provider_business_name",
            "provider_average_rating",
            "provider_ratings_count",
            "provider_is_verified",
            "category",
            "title",
            "description",
            "minimum_points",
            "is_active",
        ]


# Serializer for creating and updating Service instances,
# allowing the provider to specify the category, title, description, minimum price, and active status of the service.
class ServiceWriteSerializer(serializers.ModelSerializer):
    category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())

    class Meta:
        model = Service
        fields = ["category", "title", "description", "minimum_points", "is_active"]
