from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from utils import print_setup_link


@pytest.fixture
def setup_link_dependencies(mocker, monkeypatch):
    monkeypatch.setenv("AICT_LOGIN", "LOCAL")
    monkeypatch.setenv("FRONTEND_URL", "https://demo.example.com/")
    mocker.patch.object(print_setup_link, "get_omniadmins", return_value=["admin@example.com"])

    user = SimpleNamespace(user_id=12)
    credential = SimpleNamespace(is_verified=False, reset_token_expiry=None)
    user_repository = mocker.patch.object(print_setup_link, "UserRepository").return_value
    user_repository.get_by_email.return_value = user
    credential_repository = mocker.patch.object(
        print_setup_link, "UserCredentialRepository"
    ).return_value
    credential_repository.get_by_user_id.return_value = credential
    expires_at = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    mocker.patch.object(
        print_setup_link.CredentialService, "issue_set_password_token", return_value="token"
    )

    db = mocker.MagicMock()
    db.refresh.side_effect = lambda row: setattr(row, "reset_token_expiry", expires_at)
    return db, user_repository, credential, expires_at


def test_issues_fresh_link_for_unverified_omniadmin(setup_link_dependencies):
    db, _, _, expires_at = setup_link_dependencies

    url, actual_expiry = print_setup_link.issue_setup_link(db, " ADMIN@example.com ")

    assert url == "https://demo.example.com/set-password?token=token"
    assert actual_expiry == expires_at
    print_setup_link.CredentialService.issue_set_password_token.assert_called_once_with(db, 12)


def test_refuses_email_not_in_omniadmin_configuration(setup_link_dependencies):
    db, user_repository, _, _ = setup_link_dependencies

    with pytest.raises(print_setup_link.SetupLinkError, match="AICT_OMNIADMINS"):
        print_setup_link.issue_setup_link(db, "other@example.com")

    user_repository.get_by_email.assert_not_called()
    print_setup_link.CredentialService.issue_set_password_token.assert_not_called()


def test_refuses_when_login_mode_is_not_local(setup_link_dependencies, monkeypatch):
    db, user_repository, _, _ = setup_link_dependencies
    monkeypatch.setenv("AICT_LOGIN", "OIDC")

    with pytest.raises(print_setup_link.SetupLinkError, match="AICT_LOGIN=LOCAL"):
        print_setup_link.issue_setup_link(db, "admin@example.com")

    user_repository.get_by_email.assert_not_called()
    print_setup_link.CredentialService.issue_set_password_token.assert_not_called()


def test_refuses_to_issue_setup_link_for_verified_account(setup_link_dependencies):
    db, _, credential, _ = setup_link_dependencies
    credential.is_verified = True

    with pytest.raises(print_setup_link.SetupLinkError, match="already has a password"):
        print_setup_link.issue_setup_link(db, "admin@example.com")

    print_setup_link.CredentialService.issue_set_password_token.assert_not_called()
