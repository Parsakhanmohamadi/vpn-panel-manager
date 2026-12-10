import pytest

from app.panels.urls import validate_panel_base_url


@pytest.mark.parametrize(
    "value",
    [
        "https://example.test:8443/path/",
        "http://192.0.2.1:8000/base%20path",
        "https://[2001:db8::1]:8443/custom/",
    ],
)
def test_preserves_panel_origin_and_custom_base_path(value):
    assert validate_panel_base_url(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "example.test/admin",
        "file:///data/admin",
        "https://user:example-secret@example.test/base/",
        "https://example.test/base/?token=example-secret",
        "https://example.test/base/#example-secret",
        "https://example.test:invalid/base/",
        "https://example.test:0/base/",
        "https://example.test:65536/base/",
    ],
)
def test_rejects_malformed_or_credential_bearing_panel_urls(value):
    with pytest.raises(ValueError) as error:
        validate_panel_base_url(value)

    assert "example-secret" not in str(error.value)
