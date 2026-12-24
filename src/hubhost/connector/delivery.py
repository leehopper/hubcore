"""Send one late answer to the configured Hermes chat and read its receipt."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import suppress
from dataclasses import dataclass

from hubhost.connector.runs import DeliveryReceipt, RunRecord


@dataclass(frozen=True)
class HermesDelivery:
    profile: str
    target: str
    executable: str = "hermes"
    reconciles = False

    async def deliver(self, record: RunRecord) -> DeliveryReceipt:
        question = record.question.strip()
        if len(question) > 200:
            prefix = question[:200]
            if not question[200].isspace():
                prefix = re.sub(r"\s+\S+$", "", prefix)
            question = prefix.rstrip() + "\u2026"
        answer = record.answer or f"The request ended with {record.reason or record.status}."
        # The question is Claude's wording, often about the owner in the third person: quote and label it, or the
        # chat reads it as the agent's own words.
        text = f"Your Claude asked me: \u201c{question}\u201d\n\n{answer}"
        # Hermes treats MEDIA tags as attachment instructions even in otherwise plain text.
        text = re.sub("media:", lambda match: match[0][:-1] + "\uff1a", text, flags=re.IGNORECASE)
        text = text.replace("\x00", "\ufffd")
        try:
            process = await asyncio.create_subprocess_exec(
                self.executable,
                "-p",
                self.profile,
                "send",
                "--to",
                self.target,
                "--json",
                "--",
                text,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return DeliveryReceipt("failed", "hermes_send_unavailable")
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 90)
        except (TimeoutError, OSError, asyncio.CancelledError) as error:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            return DeliveryReceipt("unconfirmed", "delivery_receipt_unavailable", retry=False)
        return parse_receipt(stdout, process.returncode)


def parse_receipt(stdout: bytes, returncode: int | None) -> DeliveryReceipt:
    unknown = DeliveryReceipt("unconfirmed", "delivery_receipt_unavailable", retry=False)
    try:
        payload = json.loads(stdout)
    except ValueError:
        return unknown
    if not isinstance(payload, dict):
        return unknown
    if payload.get("delivery") == "partial" or payload.get("partial_success"):
        return DeliveryReceipt("unconfirmed", "partial_delivery", retry=False)
    if payload.get("delivery") == "uncertain":
        return unknown
    if payload.get("skipped"):
        return DeliveryReceipt("failed", "hermes_send_skipped")
    if returncode == 0 and payload.get("success") is True and not payload.get("error"):
        message_id, mirrored = payload.get("message_id"), payload.get("mirrored")
        return DeliveryReceipt(
            "delivered",
            reference=str(message_id) if isinstance(message_id, (str, int)) else "",
            mirrored=mirrored if isinstance(mirrored, bool) else False,
        )
    if payload.get("delivered_message_ids"):
        return DeliveryReceipt("unconfirmed", "partial_delivery", retry=False)
    if payload.get("delivery") == "none" or payload.get("retryable") is True or payload.get("success") is False:
        return DeliveryReceipt("failed", "hermes_send_failed")
    return unknown
