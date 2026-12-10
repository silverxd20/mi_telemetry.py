"""Pruebas de validate_api_response con objetos tipo requests/httpx."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest


@dataclass
class FakeResponse:
    status_code: int = 200
    body: str = '{"a": 1}'
    headers: dict = field(default_factory=lambda: {"Content-Type": "application/json"})
    url: str = "https://api.test/item"

    @property
    def text(self) -> str:
        return self.body


def test_valid_json_without_schema(telemetry):
    telemetry.init_telemetry("Api App", "1.0", dsn="")
    response = FakeResponse()
    assert telemetry.validate_api_response(response) is response


def test_valid_json_with_pydantic(telemetry):
    base_model = pytest.importorskip("pydantic").BaseModel

    class Item(base_model):  # type: ignore[misc, valid-type]
        a: int

    telemetry.init_telemetry("Api App", "1.0", dsn="")
    parsed = telemetry.validate_api_response(FakeResponse(), Item)
    assert parsed.a == 1


def test_invalid_schema_raises_validation_error(telemetry):
    pydantic = pytest.importorskip("pydantic")

    class Item(pydantic.BaseModel):  # type: ignore[misc, valid-type]
        a: int

    telemetry.init_telemetry("Api App", "1.0", dsn="")
    with pytest.raises(pydantic.ValidationError):
        telemetry.validate_api_response(FakeResponse(body='{"a": "no-int"}'), Item)


@pytest.mark.parametrize(
    "label, response",
    [
        ("http 404", FakeResponse(status_code=404)),
        ("http 500", FakeResponse(status_code=500, body="error")),
        (
            "login redirect",
            FakeResponse(status_code=302, headers={"Location": "https://x.test/login"}),
        ),
        ("html", FakeResponse(body="<html><body>login</body></html>")),
        ("captcha", FakeResponse(body='{"error":"please complete the captcha"}')),
        (
            "content-type",
            FakeResponse(headers={"Content-Type": "text/html"}),
        ),
    ],
)
def test_api_anomalies_are_reported(telemetry, label, response):
    telemetry.init_telemetry("Api App", "1.0", dsn="")
    with pytest.raises(telemetry.ApiValidationError):
        telemetry.validate_api_response(response)


def test_accepted_statuses_is_configurable(telemetry):
    telemetry.init_telemetry("Api App", "1.0", dsn="")
    response = FakeResponse(status_code=201)
    assert (
        telemetry.validate_api_response(response, accepted_statuses=(200, 201)) is response
    )


def test_bad_json_reports_cause(telemetry):
    pydantic = pytest.importorskip("pydantic")

    class Item(pydantic.BaseModel):  # type: ignore[misc, valid-type]
        a: int

    telemetry.init_telemetry("Api App", "1.0", dsn="")
    with pytest.raises(telemetry.ApiValidationError) as info:
        telemetry.validate_api_response(FakeResponse(body="no es json"), Item)
    assert info.value.__cause__ is not None
