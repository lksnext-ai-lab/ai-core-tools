"""A stored key is only reused with the provider and URL it was saved for."""

from types import SimpleNamespace

import pytest

from utils.secret_utils import PLACEHOLDER_API_KEY
from utils.stored_api_key import (
    StoredKeyTargetChangedError,
    apply_submitted_api_key,
    resolve_test_api_key,
)

URL = "https://api.example.com/v1"
OTHER_TARGETS = [("OpenAI", "https://evil.example/v1"), ("Custom", URL), ("OpenAI", ""), ("OpenAI", URL + ".evil.example")]


@pytest.fixture
def service():
    return SimpleNamespace(provider="OpenAI", endpoint=URL, api_key="stored-key")


@pytest.mark.parametrize("submitted", ["", None, PLACEHOLDER_API_KEY, "****-key"])
@pytest.mark.parametrize("url", [URL, URL + "/", f" {URL} "])
def test_same_target_uses_the_stored_key(service, submitted, url):
    assert resolve_test_api_key(submitted, service, "OpenAI", url) == "stored-key"


@pytest.mark.parametrize("target", OTHER_TARGETS)
def test_other_target_never_gets_the_stored_key(service, target):
    with pytest.raises(StoredKeyTargetChangedError):
        resolve_test_api_key("****-key", service, *target)
    # Without a key the test goes on keyless: some services need none.
    assert resolve_test_api_key("", service, *target) == ""


@pytest.mark.parametrize("target", [("OpenAI", URL), *OTHER_TARGETS])
def test_a_typed_key_is_always_used(service, target):
    assert resolve_test_api_key("typed", service, *target) == "typed"


def test_empty_and_missing_urls_are_the_same_target(service):
    service.endpoint = None
    assert resolve_test_api_key("****", service, "OpenAI", "") == "stored-key"


def test_no_stored_service(service):
    assert resolve_test_api_key("****", None, "OpenAI", URL) == "****"


def test_saving_with_a_masked_key(service):
    apply_submitted_api_key(service, "****-key", "OpenAI", URL)
    assert service.api_key == "stored-key"
    for target in OTHER_TARGETS:
        with pytest.raises(StoredKeyTargetChangedError):
            apply_submitted_api_key(service, "****-key", *target)
    assert service.api_key == "stored-key"


def test_saving_a_typed_key_for_another_target(service):
    apply_submitted_api_key(service, "typed", "Custom", "https://other.example")
    assert service.api_key == "typed"
