"""A late, final 'outcome unconfirmed' save receipt reaches the next wait once."""
from vnflight.client import BridgeClient
from vnflight.format import _late_command_result_text


def test_retired_unconfirmed_receipt_is_tagged_and_rendered():
    client = BridgeClient()
    client._command_receipt_watches = {"n-save": "save"}
    receipt = {"type": "command_result", "command": "save", "nonce": "n-save", "success": False,
               "reason": "save_write_unconfirmed", "outcome_unconfirmed": True,
               "command_retired": True, "pending": False,
               "error": "Native save failed; inspect the recovery files."}
    (tagged,) = client._tag_late_command_receipts([receipt])
    assert tagged.get("late_command_result") is True
    assert client._command_receipt_watches["n-save"].endswith("#unconfirmed-shown")
    assert "late_command_result" not in client._tag_late_command_receipts([receipt])[0]
    text = _late_command_result_text(tagged)
    assert "outcome unconfirmed" in text and "recovery files" in text and "succeeded" not in text


def test_pending_receipt_is_still_not_reported_as_late():
    client = BridgeClient()
    client._command_receipt_watches = {"n-save": "save"}
    receipt = {"type": "command_result", "command": "save", "nonce": "n-save",
               "pending": True, "execution_pending": True}
    (event,) = client._tag_late_command_receipts([receipt])
    assert not event.get("late_command_result") and "n-save" in client._command_receipt_watches
