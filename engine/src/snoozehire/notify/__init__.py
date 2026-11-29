"""Notifiers: email digest, WhatsApp Cloud API, Google Sheets sync (E6, E7, X3, ADR-0008).

Owned by the console module (docs/build/BUILD_BRIEF.md section 4).

* :mod:`.log`: the always-on console channel and per-channel dedupe.
* :mod:`.dispatcher`: fans a notification out (console, then each channel), honouring
  dedupe, the kill switch and a daily cap.
* :mod:`.email_digest`: instant mail for offers, interviews and assessments plus a daily
  digest, sent through the policy layer to the member's own address.
* :mod:`.whatsapp`: template alerts through the official WhatsApp Business Cloud API.
* :mod:`.whatsapp_webhook`: the verified inbound webhook with fixed commands, no model.
* :mod:`.sheets`: one-way Google Sheets sync through a service account.
"""
