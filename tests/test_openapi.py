"""Every application route is documented in Swagger's OpenAPI schema.

/docs, /redoc, /openapi.json, and /docs/oauth2-redirect are framework pages.
They are served, and they stay out of the schema. CORS preflight is handled
by middleware, so OPTIONS is not a route.
"""

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.main import app

# method, path, summary. These are the HTTP APIs the orchestrator serves.
APPLICATION_ROUTES = {
    ("get", "/health"): "Service health",
    ("post", "/consult"): "Consult on a project message",
    ("post", "/v1/messages"): "Send a Claude message",
    ("get", "/v1/emails/status"): "Mailbox reader status",
    ("get", "/v1/emails/unmatched"): "List unmatched mail",
    ("get", "/v1/projects/{project_id}/emails"): "List mail for a project",
    ("post", "/v1/emails/sync"): "Read new mail once",
    ("post", "/v1/emails/{message_id}/assign"): "Assign an email to a project",
    ("post", "/v1/projects/{project_id}/bidders/search"): "Search for local providers",
    ("get", "/v1/projects/{project_id}/bidders"): "List saved providers",
    ("post", "/v1/projects/{project_id}/bidders/outreach"): "Hold outreach email",
}

FRAMEWORK_ROUTES = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}

# Status codes this service documents beyond the automatic validation 422.
ERROR_CODES = {
    ("post", "/consult"): {500},
    ("post", "/v1/messages"): {500, 502, 503},
    ("get", "/v1/emails/status"): {503},
    ("get", "/v1/emails/unmatched"): {503},
    ("get", "/v1/projects/{project_id}/emails"): {400, 503},
    ("post", "/v1/emails/sync"): {503},
    ("post", "/v1/emails/{message_id}/assign"): {400, 404, 503},
    ("post", "/v1/projects/{project_id}/bidders/search"): {400},
    ("get", "/v1/projects/{project_id}/bidders"): {400},
    ("post", "/v1/projects/{project_id}/bidders/outreach"): {400, 404},
}


def _operations(schema: dict) -> dict[tuple[str, str], dict]:
    found = {}
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            if method in {"get", "post", "put", "patch", "delete"}:
                found[(method, path)] = operation
    return found


def _json_schema(response: dict) -> dict:
    content = response.get("content") or {}
    body = content.get("application/json") or {}
    schema = body.get("schema")
    assert schema, response
    assert schema != {}
    return schema


def test_openapi_lists_every_application_route():
    schema = app.openapi()
    operations = _operations(schema)

    served = set()
    for route in app.routes:
        if isinstance(route, APIRoute) and route.include_in_schema:
            for method in route.methods:
                if method in {"HEAD", "OPTIONS"}:
                    continue
                served.add((method.lower(), route.path))

    assert served == set(APPLICATION_ROUTES)
    assert set(operations) == set(APPLICATION_ROUTES)

    for key, summary in APPLICATION_ROUTES.items():
        operation = operations[key]
        assert operation["summary"] == summary
        assert operation.get("description", "").strip()
        assert operation.get("tags")
        _json_schema(operation["responses"]["200"])
        documented_errors = {int(code) for code in operation["responses"] if code.isdigit()}
        for status in ERROR_CODES.get(key, set()):
            assert status in documented_errors
            _json_schema(operation["responses"][str(status)])

    consult = schema["components"]["schemas"]["ConsultRequest"]
    assert consult["examples"][0]["message"]
    assign = schema["components"]["schemas"]["AssignBody"]
    assert assign["examples"][0]["project_id"] == "VV-1042"
    email = schema["components"]["schemas"]["EmailRecord"]["properties"]
    assert "from" in email
    assert "from_address" not in email

    messages = operations[("post", "/v1/messages")]
    validation = messages["responses"]["422"]
    assert validation["content"]["application/json"]["schema"]["$ref"].endswith("/HTTPValidationError")


def test_framework_pages_are_served_and_omitted_from_swagger():
    schema = app.openapi()
    for path in FRAMEWORK_ROUTES:
        assert path not in schema["paths"]

    with TestClient(app) as client:
        spec = client.get("/openapi.json")
        docs = client.get("/docs")
        redoc = client.get("/redoc")
    assert spec.status_code == 200
    assert spec.json()["paths"].keys() == schema["paths"].keys()
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()
    assert redoc.status_code == 200


def test_cors_preflight_is_not_an_openapi_route():
    methods = set()
    for route in app.routes:
        methods.update(method.upper() for method in getattr(route, "methods", set()))
    assert "OPTIONS" not in methods
    for methods_in_path in app.openapi()["paths"].values():
        assert "options" not in methods_in_path
