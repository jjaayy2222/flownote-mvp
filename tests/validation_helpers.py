def validate_pydantic_error_structure(error_body: dict, expected_loc: tuple):
    """
    Helper function to validate FastAPI/Pydantic validation error responses.
    Supports both the app's custom i18n handler format (``errors``) and
    standard FastAPI format (``detail``).

    Args:
        error_body: The parsed JSON body of the error response (dict)
        expected_loc: Tuple representing the expected error location (e.g. ("query", "param_name"))
    """
    if "errors" in error_body:
        assert error_body.get("status") == "error"
        assert error_body.get("status_code") == 422
        assert isinstance(error_body.get("message"), str)
        errors = error_body["errors"]
        field_name = "errors"
    else:
        assert (
            "detail" in error_body
        ), "Error response missing 'errors' or 'detail' field"
        errors = error_body["detail"]
        field_name = "detail"

    assert isinstance(errors, list), f"'{field_name}' should be a list"
    assert errors, f"'{field_name}' list is empty"

    # Validate structure of ALL error items
    for i, e in enumerate(errors):
        assert isinstance(e, dict), f"Error item {i} should be a dict"
        assert "loc" in e, f"Error item {i} missing 'loc' field"
        # Validate that 'loc' itself is a list (JSON spec) or tuple
        assert isinstance(
            e["loc"], (list, tuple)
        ), f"Error item {i} 'loc' should be a list or tuple"

    # Verify exact location match
    error_locs = [tuple(e["loc"]) for e in errors]
    assert (
        expected_loc in error_locs
    ), f"Expected error at {expected_loc}, found locations: {error_locs}"
