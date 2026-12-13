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
