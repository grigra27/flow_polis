"""A completed reminder needs a new approval. Overlapping reviews cannot race."""
import pytest

from . import transport, worker
from .test_service import confirm, env, outcome, package, post, receipt, send


@pytest.mark.django_db
def test_second_reminder_needs_new_preview(client, env):
    def reminder():
        return package(client, env, kind="reminder", reason="overdue", event="manual-1")

    earlier = reminder()
    preview = post(client, "drafts", earlier, 201)
    worker.check_reminder.return_value = True
    outcome(receipt())
    first = send(client, reminder())
    assert worker.process(first) == "accepted"
    error = post(client, f'drafts/{earlier["group_id"]}/confirm', confirm(preview), 409)
    assert error["code"] == "reminder_superseded"
    transport.submit.assert_called_once()
    second = send(client, reminder())
    assert second != first
    assert worker.process(second) == "accepted"
    assert transport.submit.call_count == worker.check_reminder.call_count == 2
