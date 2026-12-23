"""Leaving an app uses the membership row, never a pending ownership offer for the same user."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from models.app_collaborator import CollaborationRole, CollaborationStatus
from services.app_collaboration_service import AppCollaborationService

APP_ID, USER_ID = 34, 12


def _service(membership, offer=None):
    service = AppCollaborationService(MagicMock())
    service.repo = MagicMock()
    service.repo.can_user_manage_app.return_value = False
    # The unfiltered lookup may return the offer row; the membership lookup never does.
    service.repo.get_collaboration_by_app_and_user.return_value = offer or membership
    service.repo.get_membership_by_app_and_user.return_value = membership
    service._delete_collaboration_with_chat_cleanup = MagicMock(return_value=True)
    return service


def _row(role, status):
    return SimpleNamespace(app_id=APP_ID, user_id=USER_ID, role=role, status=status)


def test_member_with_a_pending_ownership_offer_can_leave():
    membership = _row(CollaborationRole.EDITOR, CollaborationStatus.ACCEPTED)
    offer = _row(CollaborationRole.OWNER, CollaborationStatus.PENDING)
    service = _service(membership, offer)

    assert service.leave_app_collaboration(APP_ID, USER_ID) is True

    service.repo.get_membership_by_app_and_user.assert_called_once_with(APP_ID, USER_ID)
    deleted = service._delete_collaboration_with_chat_cleanup.call_args.args[0]
    assert deleted is membership


def test_user_with_only_an_ownership_offer_has_nothing_to_leave():
    service = _service(membership=None, offer=_row(CollaborationRole.OWNER, CollaborationStatus.PENDING))

    with pytest.raises(ValueError, match="Collaboration not found"):
        service.leave_app_collaboration(APP_ID, USER_ID)
    service._delete_collaboration_with_chat_cleanup.assert_not_called()


def test_pending_invitation_still_cannot_be_left():
    service = _service(_row(CollaborationRole.EDITOR, CollaborationStatus.PENDING))

    with pytest.raises(ValueError, match="Can only leave accepted collaborations"):
        service.leave_app_collaboration(APP_ID, USER_ID)
