import warnings

_SCHEMAS = "#/components/schemas/"


def withdrawal_one_of_to_any_of(result, generator, request, public):
    """
    WithdrawalResponse is role-dependent (user shape or admin shape), and the
    admin shape also satisfies the user shape, so `oneOf` can never validate.
    `anyOf` is the correct union here.
    """
    schemas = result.get("components", {}).get("schemas", {})
    schema = schemas.get("WithdrawalResponse")
    if schema and "oneOf" in schema:
        schema["anyOf"] = schema.pop("oneOf")
    return result


def file_upload_schemas(result, generator, request, public):
    """
    Describe file uploads as multipart/form-data with binary parts.

    drf-spectacular renders ImageField as a `format: uri` string and offers
    JSON / urlencoded bodies on endpoints that can only take files, so
    generated clients build the wrong request. This fixes the affected
    operations without renaming any existing component.

    Documentation only: it does not change what the server accepts.
    If a target below is not found, a warning is printed, so a rename in the
    API shows up instead of silently doing nothing.
    """
    schemas = result.setdefault("components", {}).setdefault("schemas", {})
    paths = result.get("paths", {})

    def warn(message):
        warnings.warn(f"file_upload_schemas: {message}")

    def to_binary(component, prop, items=False):
        schema = schemas.get(component)
        target = schema.get("properties", {}).get(prop) if schema else None
        if target is not None and items:
            target = target.get("items")
        if target is None:
            warn(f"{component}.{prop} not found")
            return
        target["type"] = "string"
        target["format"] = "binary"
        target.pop("pattern", None)

    def multipart_only(path, method, component=None):
        operation = paths.get(path, {}).get(method)
        body = operation.get("requestBody") if operation else None
        multipart = body.get("content", {}).get("multipart/form-data") if body else None
        if multipart is None:
            warn(f"{method.upper()} {path} has no multipart request body")
            return
        if component:
            multipart["schema"] = {"$ref": f"{_SCHEMAS}{component}"}
        body["content"] = {"multipart/form-data": multipart}

    # 1. Request-only components: switch the file parts to binary in place.
    to_binary("JobRequestWrite", "images", items=True)
    to_binary("PatchedJobRequestWrite", "images", items=True)
    to_binary("JobCompletionImage", "images", items=True)
    to_binary("PatchedProviderVerification", "id_document")
    to_binary("PatchedProviderVerification", "selfie_image")

    # 2. JobRequestImage and JobProgressUpdate are also used in responses
    #    (where `image` really is a URL), so they get upload-only twins.
    schemas["JobRequestImageUpload"] = {
        "type": "object",
        "properties": {"image": {"type": "string", "format": "binary"}},
        "required": ["image"],
    }
    schemas["JobProgressUpdateUpload"] = {
        "type": "object",
        "description": "At least one of `note` or `image` is required.",
        "properties": {
            "note": {"type": "string", "maxLength": 1000},
            "image": {"type": "string", "format": "binary"},
        },
    }

    # 3. Upload endpoints take multipart only.
    multipart_only("/api/v1/jobs/", "post")
    multipart_only("/api/v1/jobs/{id}/", "patch")
    multipart_only("/api/v1/jobs/{id}/completion-images/", "post")
    multipart_only("/api/v1/jobs/{id}/images/", "post", "JobRequestImageUpload")
    multipart_only("/api/v1/jobs/{id}/progress/", "post", "JobProgressUpdateUpload")
    multipart_only("/api/v1/providers/verification/", "patch")

    return result