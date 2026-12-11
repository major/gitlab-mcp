"""Read bounded GitLab discussion and push evidence for re-review."""

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal
lazy from collections.abc import AsyncIterator

from fastmcp.exceptions import ToolError

from gitlab_mcp.common import MAX_PAGES, is_int_at_least
from gitlab_mcp.mr_common import mr_rest_path
lazy from gitlab_mcp.client import GitLabClient

_PER_PAGE = 50
_PAGE_BYTES = 2 * 1024 * 1024
_NOTE_LIMIT = 2500
_DAY = timedelta(days=1)
# Use the shortest three-year span so leap days cannot turn a coverage gap into a clean negative.
_EVENT_RETENTION = timedelta(days=3 * 365)
_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:[.,]([0-9]+))?(Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])"
)


@dataclass(frozen=True)
class SourceBranch:
    """A branch in the actual source project, which may be a fork."""

    project_id: int
    name: str
    can_download_code: bool


@dataclass(frozen=True)
class ReviewTarget:
    """An identified author's merge request and its source branch, if known."""

    project: str
    iid: int
    author_id: int
    source: SourceBranch | None


@dataclass(frozen=True)
class ReReviewEvidence:
    """Proven timestamps and optional reply ID, or a reason the check was incomplete."""

    push_at: str | None = None
    reply_at: str | None = None
    reply_note_id: int | None = None
    unchecked_reason: str | None = None


@dataclass(frozen=True, order=True)
class _Timestamp:
    """Compare exact instants without changing GitLab's timestamp for display."""

    utc_second: datetime
    fraction: str
    raw: str = field(compare=False)


@dataclass(frozen=True)
class _Reply:
    """An author's reply without its note body."""

    timestamp: _Timestamp
    note_id: int | None


class _IncompleteHistoryError(Exception):
    """A scan failed to establish complete visible history."""


def _parse_timestamp(value: object) -> _Timestamp | None:
    """Read an aware GitLab timestamp, preserving precision beyond datetime microseconds."""
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    second, fraction, offset = match.groups()
    try:
        utc_second = datetime.fromisoformat(second + offset).astimezone(UTC)
    except OverflowError, ValueError:
        return None
    return _Timestamp(utc_second, (fraction or "").rstrip("0"), match[0])


async def _history_pages(
    client: GitLabClient,
    path: str,
    kind: Literal["discussions", "push_events"],
    **params: str,
) -> AsyncIterator[list[object]]:
    """Yield bounded REST pages, then raise if pagination could not finish."""
    for page in range(1, MAX_PAGES + 1):
        try:
            items, next_page = await client.get_bounded_json(
                path, require_next_page_header=True, max_bytes=_PAGE_BYTES, page=page, per_page=_PER_PAGE, **params
            )
        except ToolError:
            raise _IncompleteHistoryError(f"{kind}_unavailable") from None
        if not isinstance(items, list) or len(items) > _PER_PAGE:
            raise _IncompleteHistoryError(f"invalid_{kind}_data")
        yield items
        # Empty pages can still have a continuation. Never follow a skipped or repeated page.
        if next_page is None:
            return
        if next_page != page + 1:
            raise _IncompleteHistoryError(f"invalid_{kind}_pagination")
    raise _IncompleteHistoryError(f"{kind}_page_limit")


def _discussion_notes(discussion: object) -> tuple[bool, list[object]]:
    """Read the visible notes embedded in one REST discussion, in GitLab's order."""
    if not isinstance(discussion, dict):
        raise _IncompleteHistoryError("invalid_discussions_data")
    individual, notes = discussion.get("individual_note"), discussion.get("notes")
    if not isinstance(individual, bool) or not isinstance(notes, list) or not notes:
        raise _IncompleteHistoryError("invalid_discussions_data")
    return individual, notes


def _discussion_signals(
    notes: list[object], *, individual: bool, reviewer_id: int, author_id: int
) -> tuple[_Timestamp | None, _Reply | None]:
    """Find the latest reviewer note and latest author reply in one discussion."""
    latest_review = latest_reply = None
    for index, note in enumerate(notes):
        if not isinstance(note, dict) or not isinstance(note.get("system"), bool):
            raise _IncompleteHistoryError("invalid_discussions_data")
        if note["system"]:
            continue
        author = note.get("author")
        actor_id = author.get("id") if isinstance(author, dict) else None
        timestamp = _parse_timestamp(note.get("created_at"))
        if not is_int_at_least(actor_id, 1) or timestamp is None:
            raise _IncompleteHistoryError("invalid_discussions_data")
        if actor_id == reviewer_id and (latest_review is None or timestamp > latest_review):
            latest_review = timestamp
        if (
            not individual
            and index > 0
            and actor_id == author_id
            and (latest_reply is None or timestamp > latest_reply.timestamp)
        ):
            note_id = note.get("id")
            latest_reply = _Reply(timestamp, note_id if is_int_at_least(note_id, 1) else None)
    return latest_review, latest_reply if latest_review is not None else None


async def _read_discussions(
    client: GitLabClient, target: ReviewTarget, reviewer_id: int
) -> tuple[_Timestamp | None, _Reply | None]:
    """Scan all visible discussions before using the newest review as a cutoff."""
    cutoff = reply = None
    note_count = 0
    path = f"{mr_rest_path(target.project, target.iid)}/discussions"
    async for page in _history_pages(client, path, "discussions"):
        for discussion in page:
            individual, notes = _discussion_notes(discussion)
            note_count += len(notes)
            if note_count > _NOTE_LIMIT:
                raise _IncompleteHistoryError("discussion_note_limit")
            review, candidate = _discussion_signals(
                notes, individual=individual, reviewer_id=reviewer_id, author_id=target.author_id
            )
            if review is not None and (cutoff is None or review > cutoff):
                cutoff = review
            if candidate is not None and (reply is None or candidate.timestamp > reply.timestamp):
                reply = candidate
    # A reply after the global cutoff is also after the reviewer's participation in its own discussion.
    return cutoff, reply if cutoff is not None and reply is not None and reply.timestamp > cutoff else None


def _verified_push(event: object, source: SourceBranch, author_id: int, cutoff: _Timestamp) -> _Timestamp | None:
    """Verify a later branch update, or flag a potentially relevant event with missing attribution."""
    if not isinstance(event, dict):
        raise _IncompleteHistoryError("invalid_push_events_data")
    project_id, actor_id = event.get("project_id"), event.get("author_id")
    if (is_int_at_least(project_id, 1) and project_id != source.project_id) or (
        is_int_at_least(actor_id, 1) and actor_id != author_id
    ):
        return None
    data = event.get("push_data")
    if not isinstance(data, dict):
        data = {}
    action, ref_type, ref = data.get("action"), data.get("ref_type"), data.get("ref")
    if action in ("created", "removed") or ref_type == "tag" or (isinstance(ref, str) and ref and ref != source.name):
        return None
    timestamp = _parse_timestamp(event.get("created_at"))
    if timestamp is None:
        raise _IncompleteHistoryError("invalid_push_events_data")
    if timestamp <= cutoff:
        return None
    if (
        not is_int_at_least(project_id, 1)
        or not is_int_at_least(actor_id, 1)
        or action != "pushed"
        or ref_type != "branch"
        or ref != source.name
    ):
        raise _IncompleteHistoryError("push_attribution_missing")
    return timestamp


async def _scan_push_events(
    pages: AsyncIterator[list[object]], source: SourceBranch, author_id: int, cutoff: _Timestamp
) -> tuple[_Timestamp | None, str | None]:
    """Return the newest verified push seen and any reason the scan was incomplete."""
    latest = reason = None
    try:
        async for page in pages:
            # GitLab orders events by ID. A later page can have a newer timestamp.
            for event in page:
                try:
                    push = _verified_push(event, source, author_id, cutoff)
                except _IncompleteHistoryError as exc:
                    reason = reason or str(exc)
                    continue
                if push is not None and (latest is None or push > latest):
                    latest = push
    except _IncompleteHistoryError as exc:
        reason = str(exc)
    return latest, reason


async def _read_push_events(
    client: GitLabClient, source: SourceBranch | None, author_id: int, cutoff: _Timestamp
) -> tuple[_Timestamp | None, str | None]:
    """Check the source project feed and look for author feed proof if the project scan hits its cap."""
    if source is None:
        return None, "source_branch_unavailable"
    # GitLab can return a successful feed while hiding push rows from users without this permission.
    if not source.can_download_code:
        return None, "push_events_unavailable"
    review_day = cutoff.utc_second.date()
    # `after` is exclusive and date-only, so include the whole UTC day of the review.
    after = max(review_day, date.min + _DAY) - _DAY
    project_pages = _history_pages(
        client, f"/projects/{source.project_id}/events", "push_events", action="pushed", after=after.isoformat()
    )
    latest, reason = await _scan_push_events(project_pages, source, author_id, cutoff)
    if reason is None and cutoff.utc_second <= datetime.now(UTC) - _EVENT_RETENTION:
        reason = "push_history_expired"
    if latest is None and reason == "push_events_page_limit":
        # Pad the exclusive date filter for the instance time zone. Omit it if the date would underflow.
        padding = 2 * _DAY
        params = {"after": (review_day - padding).isoformat()} if review_day >= date.min + padding else {}
        author_pages = _history_pages(client, f"/users/{author_id}/events", "push_events", action="pushed", **params)
        # The author feed can prove a push, but it cannot resolve the project feed's coverage gap.
        latest, _ = await _scan_push_events(author_pages, source, author_id, cutoff)
    return latest, reason


async def check_re_review(client: GitLabClient, target: ReviewTarget, reviewer_id: int) -> ReReviewEvidence:
    """Return only proven author activity after the reviewer's latest visible human note."""
    try:
        cutoff, reply = await _read_discussions(client, target, reviewer_id)
    except _IncompleteHistoryError as exc:
        return ReReviewEvidence(unchecked_reason=str(exc))
    if cutoff is None:
        return ReReviewEvidence()
    push, reason = await _read_push_events(client, target.source, target.author_id, cutoff)
    return ReReviewEvidence(
        push_at=push.raw if push is not None else None,
        reply_at=reply.timestamp.raw if reply is not None else None,
        reply_note_id=reply.note_id if reply is not None else None,
        unchecked_reason=reason if push is None and reply is None else None,
    )
