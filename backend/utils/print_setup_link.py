"""Issue and print a LOCAL set-password link for a configured omniadmin."""

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Tuple

from sqlalchemy.orm import Session

from db.database import SessionLocal
from repositories.user_credential_repository import UserCredentialRepository
from repositories.user_repository import UserRepository
from services.auth.credential_service import CredentialService, CredentialError
from utils.config import get_omniadmins


class SetupLinkError(ValueError):
    """Raised when an omniadmin setup link cannot safely be issued."""


def issue_setup_link(db: Session, email: str) -> Tuple[str, datetime]:
    """Issue a fresh setup link for an unverified, configured LOCAL omniadmin.

    Issuing a new link invalidates any previously issued set-password token.
    """
    login_mode = os.getenv("AICT_LOGIN", "OIDC").strip().upper()
    if login_mode != "LOCAL":
        raise SetupLinkError("Set-password links can only be issued when AICT_LOGIN=LOCAL.")

    normalized_email = email.strip().lower()
    if normalized_email not in get_omniadmins():
        raise SetupLinkError(
            "The email must be listed in AICT_OMNIADMINS before a setup link can be issued."
        )

    user = UserRepository(db).get_by_email(normalized_email)
    if user is None:
        raise SetupLinkError(
            "The omniadmin account has not been provisioned yet. Check AICT_OMNIADMINS "
            "and the backend startup logs, then retry."
        )

    credential_repository = UserCredentialRepository(db)
    credential = credential_repository.get_by_user_id(user.user_id)
    if credential is None:
        raise SetupLinkError("The omniadmin account has no LOCAL credential.")
    if credential.is_verified:
        raise SetupLinkError(
            "The omniadmin already has a password. Use the authenticated admin reset-link flow instead."
        )

    try:
        token = CredentialService.issue_set_password_token(db, user.user_id)
    except CredentialError as exc:
        raise SetupLinkError(str(exc)) from exc

    db.refresh(credential)
    expires_at = credential.reset_token_expiry
    if expires_at is None:
        raise SetupLinkError("The token was issued without an expiry; no link was printed.")
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    else:
        expires_at = expires_at.astimezone(timezone.utc)

    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
    return f"{frontend_url}/set-password?token={token}", expires_at


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Issue and print a fresh set-password link for a configured LOCAL omniadmin."
    )
    parser.add_argument("email", help="Email address listed in AICT_OMNIADMINS")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        url, expires_at = issue_setup_link(db, args.email)
    except SetupLinkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()

    print("A fresh one-time set-password link was issued; any previous pending link is now invalid.")
    print(f"Expires at: {expires_at.isoformat()}")
    print(f"Link: {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
