"""Read and render new capture failures in watched Slack conversations.

Unreadable mirrors fail open to no notices.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hubhost import extractor
from hubhost import slack_artifact_common as sac
from hubhost.artifact_state import STATE_PENDING, STATE_PERMANENT, ledger_artifacts
from hubhost.cloud_urls import classify_url
from hubhost.intake_allowlist import IntakeAllowlist
from hubhost.slack_fetch import capture_sources
from hubhost.slack_inventory import KIND_FILE, Occurrence, mirror_frontmatter, read_inventory
from hubhost.slack_settings import SlackSettings


@dataclass(frozen=True)
class CaptureNotice:
    message: str
    minimum_attempts: int = 1


# None keeps the reason in the ledger without notifying. Unclassified reasons alert.
_NOTICES: dict[str, CaptureNotice | None] = {
    sac.REASON_AUTH: CaptureNotice(
        "Slack rejected capture access. Reauthorize the Slack user token with the required scopes.",
        sac.ESCALATE_ATTEMPTS,
    ),
    sac.REASON_CANVAS_SCOPE: CaptureNotice(
        "Slack canvas capture lacks permission. Add canvases:read to the Slack user token scopes "
        "and reauthorize the app."
    ),
    extractor.REASON_MISSING_DEP: CaptureNotice(
        "Capture is missing a dependency. Restore the credential or tool named in the ledger."
    ),
    extractor.REASON_HTML_RENDERER: CaptureNotice(
        "The HTML renderer is unavailable. Restore the Chromium renderer on the capture host."
    ),
    sac.REASON_NETWORK: CaptureNotice(
        "Capture requests keep failing. Restore connectivity to the source.", sac.ESCALATE_ATTEMPTS
    ),
    sac.REASON_WEB_REQUEST: None,
    extractor.REASON_EXTRACTION: CaptureNotice(
        "Text extraction keeps failing. Repair the extractor using the ledger diagnostics.",
        sac.ESCALATE_ATTEMPTS,
    ),
    # One image can keep failing while the model is healthy, so it sends no notice.
    extractor.REASON_IMAGE_MODEL: None,
    sac.REASON_CANVAS_NOT_VISIBLE: None,
    sac.REASON_RATELIMITED: None,
    sac.REASON_SLIDES_EXPORT: None,
    extractor.REASON_HTML_DYNAMIC: None,
    extractor.REASON_UNSUPPORTED_FORMAT: None,
    extractor.REASON_UNSUPPORTED_OCR: None,
    extractor.REASON_UNSUPPORTED_ARCHIVE: None,
    sac.REASON_UNSUPPORTED_SURFACE: None,
    sac.REASON_UNRESOLVABLE_HOST: None,
    sac.REASON_CREDENTIALED_SURFACE: None,
    extractor.REASON_NO_TEXT: None,
    sac.REASON_OVERSIZE: None,
    sac.REASON_FILTERED_PERSONAL: None,
    extractor.REASON_IMAGE_TOO_SMALL: None,
    extractor.REASON_IMAGE_DEFERRED: None,
    sac.REASON_CONTENT_BLOCKED: None,
    sac.REASON_CROSS_TEAM: None,
    sac.REASON_ABANDONED: None,
    sac.REASON_ABANDONED_AUTO: None,
}
_UNCLASSIFIED = CaptureNotice("")


@dataclass(frozen=True)
class ArtifactFailure:
    reason: str
    channel: str
    date: str
    occurrence: Occurrence
    surface: str


def read_failures(
    config: SlackSettings, vault: Path, reasons: dict[str, str], allow: IntakeAllowlist
) -> list[ArtifactFailure]:
    """Join failed ledger keys to current inventories of watched sources."""
    if not reasons:
        return []
    mirrors: dict[str, dict[str, str]] = {}
    sources = set(capture_sources(config, allow.sections, datetime.now(UTC), set(), config.owner))
    for key, reason in reasons.items():
        mirror = key.partition("::")[0]
        match = sac.MIRROR_RE.fullmatch(mirror)
        if match and (match[1], match[5].upper()) in sources:
            mirrors.setdefault(mirror, {})[key] = reason
    failures = []
    for mirror, reasons in sorted(mirrors.items()):
        failures.extend(_mirror_failures(vault, mirror, reasons, allow.names))
    return failures


def _mirror_failures(
    vault: Path,
    mirror: str,
    reasons: dict[str, str],
    names: dict[str, str],
) -> list[ArtifactFailure]:
    path = vault / mirror
    if not path.resolve().is_relative_to(vault.resolve()):
        return []
    try:
        fm = mirror_frontmatter(path.read_text())
    except OSError:
        return []
    cid = str(fm.get("slack_channel") or "")
    failures = []
    for occ in read_inventory(fm)[1]:
        key = sac.ledger_key(mirror, occ)
        reason = reasons.get(key)
        surface = classify_url(occ.url or "")[0]
        # Drive denials share auth_error with Slack. External Slack files can be Drive unfurls.
        external = surface.startswith("drive_") or occ.is_external or occ.mode == "external"
        if reason and not (reason == sac.REASON_AUTH and external):
            failures.append(
                ArtifactFailure(reason, names.get(cid, cid), "/".join(mirror.split("/")[4:6]), occ, surface)
            )
    return failures


def _example(failure: ArtifactFailure, scrub: Callable[..., str]) -> str:
    occ = failure.occurrence
    kind = {
        "drive_doc": "doc",
        "drive_sheet": "sheet",
        "drive_slide": "slides",
        "drive_file": "file",
    }.get(failure.surface, occ.filetype or "file")
    channel = scrub(failure.channel, cap=100)
    label = scrub(occ.label, cap=180)
    return f"#{channel} {failure.date.replace('/', '-')} · {label} ({scrub(kind, cap=30)})"


def snapshot(ledger: dict) -> dict[str, str]:
    """Capture parked reasons and pending failures that reached their notice threshold."""
    reportable = {}
    for key, row in ledger_artifacts(ledger).items():
        if not isinstance(key, str) or not isinstance(row, dict) or not row.get("reason"):
            continue
        reason = str(row["reason"])
        notice = _NOTICES.get(reason, _UNCLASSIFIED)
        state = row.get("state")
        parked = state == STATE_PERMANENT and not sac.legacy_static_html(key, row)
        due = state == STATE_PENDING and notice is not None and int(row.get("attempts") or 0) >= notice.minimum_attempts
        if parked or due:
            reportable[key] = reason
    return reportable


def _render_notice(reason: str, failures: list[ArtifactFailure], scrub: Callable[..., str]) -> str:
    notice = _NOTICES.get(reason)
    message = (
        notice.message
        if notice
        else f"Unrecognized capture failure ({scrub(reason, cap=80)}). Check the capture ledger."
    )
    if reason == sac.REASON_CANVAS_SCOPE:
        subject = "Slack canvas" if len(failures) == 1 else "Slack canvases"
    else:
        subjects = {
            "Slack file"
            if failure.occurrence.kind == KIND_FILE
            else "Drive file"
            if failure.surface.startswith("drive_")
            else "web link"
            for failure in failures
        }
        subject = next(iter(subjects)) if len(subjects) == 1 else "item"
        if len(failures) > 1:
            subject += "s"
    examples = " | ".join(_example(failure, scrub) for failure in failures[:3])
    return f"⚠ hub-files: {len(failures)} {subject} not read: {message} Examples: {examples}"


def run_problems(
    before: dict[str, str],
    config: SlackSettings,
    vault: Path,
    ledger: dict,
    allow: IntakeAllowlist,
    scrub: Callable[..., str],
) -> list[str]:
    """One notice per cause for items newly reportable under that reason."""
    groups: dict[str, list[ArtifactFailure]] = defaultdict(list)
    newly_reportable = {}
    for key, reason in snapshot(ledger).items():
        prior = before.get(key)
        # Legacy automatic abandonment already counted as escalation for these reasons.
        if prior == reason or (prior == sac.REASON_ABANDONED_AUTO and reason in sac.BACKOFF_REASONS):
            continue
        if _NOTICES.get(reason, _UNCLASSIFIED) is not None:
            newly_reportable[key] = reason
    for failure in read_failures(config, vault, newly_reportable, allow):
        groups[failure.reason].append(failure)
    return [_render_notice(reason, failures, scrub) for reason, failures in sorted(groups.items())]
