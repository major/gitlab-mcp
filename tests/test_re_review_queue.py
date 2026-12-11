"""Behavioral tests for the merge request re-review queue 🧪."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
from fastmcp import Client
from mcp.types import TextContent

from gitlab_mcp import mcp
from gitlab_mcp.common import MAX_PAGES
from mcp_helpers import call_tool, call_tool_result

TOOL = "list_re_review_queue"
GITLAB = "https://gitlab.example.com"
GRAPHQL = f"{GITLAB}/api/graphql"
PROJECT = "group/subgroup/project"
ARGS = {"project": PROJECT}
WEB_URL = f"{GITLAB}/{PROJECT}/-/merge_requests"
MR_PATH = f"/api/v4/projects/{quote(PROJECT, safe='')}/merge_requests"
FORK_ID = 81
EVENTS = f"{GITLAB}/api/v4/projects/{FORK_ID}/events"
BRANCH = "feature/parser"
REVIEWER = 42
AUTHOR = 17
OTHER_USER = 23
AUTHOR_EVENTS = f"{GITLAB}/api/v4/users/{AUTHOR}/events"
REVIEW_DAY = datetime.now(UTC).date() - timedelta(days=1)
PREVIOUS_DAY = REVIEW_DAY - timedelta(days=1)
BEFORE_REVIEW = f"{PREVIOUS_DAY}T23:59:59Z"
REVIEW_AT = f"{REVIEW_DAY}T00:00:00.100000Z"
SAME_INSTANT = f"{PREVIOUS_DAY}T19:00:00.100-05:00"
PUSH_AT = f"{REVIEW_DAY}T00:00:00.200Z"
REPLY_AT = f"{REVIEW_DAY}T00:00:00.300Z"
LATER = f"{REVIEW_DAY}T00:00:01Z"
MATCHES = "iid\ttitle\tauthor\tweb_url\tdraft\tauthor_push_at\tauthor_reply_at\tauthor_reply_url"
UNCHECKED = "iid\tweb_url\treason"
EMPTY_QUEUE = {"matches": MATCHES, "unchecked": UNCHECKED, "next_cursor": None}


def candidate(iid: int = 1, *, author_id: int = AUTHOR, **fields: Any) -> dict[str, Any]:
    """Build an open GraphQL candidate that defaults to using a fork."""
    return {
        "iid": str(iid),
        "title": f"MR {iid}",
        "author": {"id": f"gid://gitlab/User/{author_id}", "username": "contributor"},
        "webUrl": f"{WEB_URL}/{iid}",
        "draft": False,
        "sourceProjectId": FORK_ID,
        "sourceProject": {"userPermissions": {"downloadCode": True}},
        "sourceBranch": BRANCH,
    } | fields


def candidate_page(*nodes: dict[str, Any], next_cursor: str | None = None) -> httpx.Response:
    """Wrap the candidate connection and authenticated identity in a GraphQL response."""
    connection = {"nodes": list(nodes), "pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor}}
    data = {"currentUser": {"id": f"gid://gitlab/User/{REVIEWER}"}, "project": {"mergeRequests": connection}}
    return httpx.Response(200, json={"data": data})


def note(note_id: int, at: str = REVIEW_AT, *, author_id: int = REVIEWER, **fields: Any) -> dict[str, Any]:
    """Build one REST note with a numeric author ID and a body that must stay private."""
    return {
        "id": note_id,
        "author": {"id": author_id},
        "created_at": at,
        "body": "Private review text",
        "system": False,
    } | fields


def discussion(*notes: dict[str, Any], individual: bool = False) -> dict[str, Any]:
    """Wrap notes in a REST discussion, optionally a standalone comment."""
    return {"id": f"{notes[0]['id']:040x}", "individual_note": individual, "notes": list(notes)}


def discussions_url(iid: int = 1) -> str:
    """Return the discussion endpoint on the target MR's encoded project path."""
    return f"{GITLAB}{MR_PATH}/{iid}/discussions"


def rest_page(*items: dict[str, Any], next_page: str = "") -> httpx.Response:
    """Wrap REST records with explicit offset pagination."""
    return httpx.Response(200, json=list(items), headers={"X-Next-Page": next_page})


def capped_history(*first_page: dict[str, Any]) -> list[httpx.Response]:
    """Build a feed whose last readable page still advertises the next page."""
    pages = [rest_page(next_page=str(page + 1)) for page in range(2, MAX_PAGES + 1)]
    return [rest_page(*first_page, next_page="2"), *pages]


def push(at: str = PUSH_AT, *, data: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    """Build an event for a push to the candidate's source branch."""
    push_data = {
        "ref": BRANCH,
        "ref_type": "branch",
        "action": "pushed",
        "commit_from": "a" * 40,
        "commit_to": "b" * 40,
    }
    return {
        "created_at": at,
        "project_id": FORK_ID,
        "author_id": AUTHOR,
        "action_name": "pushed to",
        "push_data": push_data | (data or {}),
    } | fields


@respx.mock
async def test_reports_fork_push_and_resolved_reply_past_fifty_notes(gitlab_env):
    """Keep both newest signals, including a reply beyond the old GraphQL note window."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=candidate_page(candidate(draft=True)))
    inline = note(
        1,
        type="DiffNote",
        position={"new_path": "parser.py", "new_line": 12, "position_type": "text"},
        resolvable=True,
        resolved=True,
    )
    long_thread = discussion(
        inline,
        note(2, PUSH_AT, author_id=AUTHOR),
        *(note(i, PUSH_AT, author_id=OTHER_USER) for i in range(3, 51)),
        note(51, REPLY_AT, author_id=AUTHOR, resolvable=True, resolved=True),
    )
    discussions = respx.get(discussions_url()).mock(
        return_value=rest_page(long_thread, discussion(note(52, LATER, system=True), individual=True)),
    )
    # Only the fork feed is mocked. GitLab orders these events by ID, not creation time.
    events = respx.get(EVENTS).mock(
        side_effect=[
            rest_page(push(f"{REVIEW_DAY}T00:00:00.150Z", id=102), next_page="2"),
            rest_page(push(id=101)),
        ],
    )

    # Act
    result = await call_tool_result(TOOL, ARGS)

    # Assert
    assert discussions.call_count == 1
    path = discussions.calls.last.request.url.raw_path.partition(b"?")[0]
    assert path == f"{MR_PATH}/1/discussions".encode()
    assert [call.request.url.params.get("page", "1") for call in events.calls] == ["1", "2"]
    for call in events.calls:
        assert call.request.url.params["action"] == "pushed"
        assert call.request.url.params["after"] == PREVIOUS_DAY.isoformat()
    assert result.structured_content == EMPTY_QUEUE | {
        "matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\ttrue\t{PUSH_AT}\t{REPLY_AT}\t{WEB_URL}/1#note_51",
    }
    assert all("Private review text" not in block.text for block in result.content if isinstance(block, TextContent))


@pytest.mark.parametrize("page_two_denied", [False, True], ids=["newer-review", "read-failed"])
@respx.mock
async def test_discussion_cutoff_requires_the_second_page(gitlab_env, page_two_denied):
    """A first-page signal is not enough when a later discussion can move the review cutoff."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    first = rest_page(discussion(note(1), note(2, REPLY_AT, author_id=AUTHOR)), next_page="2")
    later_review = discussion(note(3, REPLY_AT, author_id=OTHER_USER), note(4, LATER))
    second = httpx.Response(403) if page_two_denied else rest_page(later_review)
    discussions = respx.get(discussions_url()).mock(side_effect=[first, second])
    if not page_two_denied:
        respx.get(EVENTS).mock(return_value=rest_page(push()))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert [call.request.url.params.get("page", "1") for call in discussions.calls] == ["1", "2"]
    expected = {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tdiscussions_unavailable"} if page_two_denied else {}
    assert result == EMPTY_QUEUE | expected


@pytest.mark.parametrize(
    ("kind", "next_page", "reason"),
    [
        pytest.param("discussions", "6", "discussions_page_limit", id="discussions"),
        pytest.param("push_events", "6", "push_events_page_limit", id="both-event-feeds-capped"),
        pytest.param("push_events", "7", "invalid_push_events_pagination", id="invalid-project-continuation"),
    ],
)
@respx.mock(assert_all_called=False)
async def test_incomplete_history_stops_at_page_cap(gitlab_env, kind, next_page, reason, respx_mock: respx.MockRouter):
    """Keep incomplete history unchecked and only fall back for a valid project continuation."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    if kind == "push_events":
        respx_mock.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
        url = EVENTS
    else:
        url = discussions_url()
    pages = capped_history()
    pages[-1] = rest_page(next_page=next_page)
    history = respx_mock.get(url).mock(side_effect=pages)
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(side_effect=capped_history())

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    expected_pages = ["1", "2", "3", "4", "5"]
    assert [call.request.url.params["page"] for call in history.calls] == expected_pages
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\t{reason}"}
    if reason == "push_events_page_limit":
        assert [call.request.url.params["page"] for call in author_events.calls] == expected_pages
    else:
        assert not author_events.called


@pytest.mark.parametrize("later_page_denied", [False, True], ids=["complete", "later-page-denied"])
@respx.mock(assert_all_called=False)
async def test_project_page_cap_recovers_latest_proven_author_push(
    gitlab_env, later_page_denied, respx_mock: respx.MockRouter
):
    """Read the author's feed after the project cap and keep proof even if a later read fails."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    # This cutoff is just after midnight UTC, but its timestamp is written with the prior local date.
    notes = discussion(note(1, SAME_INSTANT), note(2, REPLY_AT, author_id=AUTHOR))
    respx_mock.get(discussions_url()).mock(return_value=rest_page(notes))
    project_events = respx_mock.get(EVENTS).mock(side_effect=capped_history(push(data={"ref": None})))
    author_pages = [
        rest_page(next_page="2"),
        rest_page(push(id=103), push(LATER, id=102), next_page="3"),
        rest_page(push(REPLY_AT, id=101), next_page="4" if later_page_denied else ""),
    ]
    if later_page_denied:
        author_pages.append(httpx.Response(403))
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(side_effect=author_pages)

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert [call.request.url.params["page"] for call in project_events.calls] == ["1", "2", "3", "4", "5"]
    event_paths = [call.request.url.path for call in respx_mock.calls if call.request.url.path.endswith("/events")]
    assert event_paths == [httpx.URL(EVENTS).path] * 5 + [httpx.URL(AUTHOR_EVENTS).path] * len(author_pages)
    padded_after = (REVIEW_DAY - timedelta(days=2)).isoformat()
    assert [dict(call.request.url.params) for call in author_events.calls] == [
        {"action": "pushed", "after": padded_after, "per_page": "50", "page": str(page)}
        for page in range(1, len(author_pages) + 1)
    ]
    assert all(call.request.url.params["after"] == PREVIOUS_DAY.isoformat() for call in project_events.calls)
    assert result == EMPTY_QUEUE | {
        "matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse\t{LATER}\t{REPLY_AT}\t{WEB_URL}/1#note_2",
    }


@pytest.mark.parametrize(
    "author_page",
    [
        pytest.param(rest_page(push(project_id=FORK_ID + 1)), id="wrong-project"),
        pytest.param(rest_page(push(author_id=OTHER_USER)), id="wrong-author"),
        pytest.param(rest_page(push(data={"ref": f"{BRANCH}-extra"})), id="different-branch"),
        pytest.param(rest_page(push(SAME_INSTANT)), id="equal-instant"),
        pytest.param(
            rest_page(push(data={"ref": None, "ref_count": 3, "commit_from": None, "commit_to": None})),
            id="bulk-no-ref",
        ),
        pytest.param(
            rest_page({key: value for key, value in push().items() if key != "author_id"}),
            id="missing-actor",
        ),
        pytest.param(rest_page(), id="terminal-empty"),
        pytest.param(httpx.Response(403), id="denied"),
        pytest.param(httpx.Response(200, json=[push()]), id="missing-pagination-header"),
        pytest.param(rest_page(next_page="3"), id="skipped-page"),
    ],
)
@respx.mock(assert_all_called=False)
async def test_author_feed_without_proof_keeps_project_page_limit(
    gitlab_env, author_page, respx_mock: respx.MockRouter
):
    """An author feed that cannot prove a push does not resolve the original project cap."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    respx_mock.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
    respx_mock.get(EVENTS).mock(side_effect=capped_history())
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(return_value=author_page)

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert [call.request.url.params["page"] for call in author_events.calls] == ["1"]
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tpush_events_page_limit"}


@respx.mock(assert_all_called=False)
async def test_project_page_cap_with_proven_push_does_not_read_author_feed(gitlab_env, respx_mock: respx.MockRouter):
    """Keep a proven project push without looking for a newer one in the author's feed."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    respx_mock.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
    events = respx_mock.get(EVENTS).mock(side_effect=capped_history(push()))
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(return_value=rest_page(push(LATER)))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert [call.request.url.params["page"] for call in events.calls] == ["1", "2", "3", "4", "5"]
    assert not author_events.called
    assert result == EMPTY_QUEUE | {"matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse\t{PUSH_AT}\t\t"}


@respx.mock(assert_all_called=False)
async def test_ignores_unrelated_notes_and_pushes_without_a_later_attributed_change(
    gitlab_env, respx_mock: respx.MockRouter
):
    """Only a later author reply or push scoped to this source branch can match."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    respx_mock.get(discussions_url()).mock(
        return_value=rest_page(
            discussion(note(1, BEFORE_REVIEW, author_id=AUTHOR), note(2)),
            discussion(note(3), note(4, SAME_INSTANT, author_id=AUTHOR), note(5, PUSH_AT, author_id=OTHER_USER)),
            discussion(note(6, REPLY_AT, author_id=AUTHOR), individual=True),
            discussion(note(7, REPLY_AT, author_id=OTHER_USER), note(8, LATER, author_id=AUTHOR)),
        ),
    )
    events = respx_mock.get(EVENTS).mock(
        return_value=rest_page(
            push(author_id=OTHER_USER),
            push(project_id=FORK_ID + 1),
            push(data={"ref": "feature/unrelated"}),
            push(data={"ref_type": "tag"}),
            push(data={"action": "removed", "commit_to": None}),
            push(SAME_INSTANT),
            push(BEFORE_REVIEW),
        ),
    )
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(return_value=rest_page(push()))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert events.call_count == 1
    assert not author_events.called
    assert result == EMPTY_QUEUE


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            push(data={"ref": None, "ref_count": 3, "commit_from": None, "commit_to": None}),
            id="bulk-no-ref",
        ),
        pytest.param({key: value for key, value in push().items() if key != "author_id"}, id="missing-actor"),
    ],
)
@respx.mock
async def test_later_push_with_missing_attribution_is_unchecked(gitlab_env, event):
    """Relevant but unattributable push activity is not a confirmed push or a clean negative."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    respx.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
    respx.get(EVENTS).mock(return_value=rest_page(event))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tpush_attribution_missing"}


@pytest.mark.parametrize("has_reply", [False, True], ids=["unchecked", "reply-only"])
@respx.mock(assert_all_called=False)
async def test_inaccessible_fork_feed_does_not_hide_a_confirmed_reply(
    gitlab_env, has_reply, respx_mock: respx.MockRouter
):
    """A failed fork feed only makes the candidate unchecked when a reply did not already match."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    notes = [note(1), note(2, REPLY_AT, author_id=AUTHOR)] if has_reply else [note(1)]
    respx_mock.get(discussions_url()).mock(return_value=rest_page(discussion(*notes)))
    events = respx_mock.get(EVENTS).mock(return_value=httpx.Response(403))
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(return_value=rest_page())

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert events.call_count == 1
    assert not author_events.called
    if has_reply:
        expected = {"matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse\t\t{REPLY_AT}\t{WEB_URL}/1#note_2"}
    else:
        expected = {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tpush_events_unavailable"}
    assert result == EMPTY_QUEUE | expected


@respx.mock
async def test_empty_event_feed_does_not_cover_a_review_before_retention(gitlab_env):
    """A readable event feed cannot rule out pushes that GitLab no longer retains."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=candidate_page(candidate()))
    old_review = note(1, "2001-05-15T12:00:00Z")
    respx.get(discussions_url()).mock(return_value=rest_page(discussion(old_review, individual=True)))
    events = respx.get(EVENTS).mock(return_value=rest_page())

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert events.call_count == 1
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tpush_history_expired"}


@pytest.mark.parametrize("missing_field", ["sourceProjectId", "sourceBranch"])
@respx.mock(assert_all_called=False)
async def test_missing_source_identifier_is_unchecked_without_a_reply(
    gitlab_env, missing_field, respx_mock: respx.MockRouter
):
    """Without both source identifiers, do not look for pushes in any project."""
    # Arrange
    respx_mock.post(GRAPHQL).mock(return_value=candidate_page(candidate() | {missing_field: None}))
    respx_mock.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
    events = respx_mock.get(EVENTS).mock(return_value=rest_page())
    author_events = respx_mock.get(AUTHOR_EVENTS).mock(return_value=rest_page())

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert not events.called
    assert not author_events.called
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tsource_branch_unavailable"}


@pytest.mark.parametrize(
    "source_project",
    [
        pytest.param({"userPermissions": {"downloadCode": False}}, id="download-denied"),
        pytest.param(None, id="source-project-not-visible"),
    ],
)
async def test_unverified_source_access_leaves_pushes_unchecked(gitlab_env, source_project):
    """Do not read the event feed when GitLab may silently hide its push rows."""
    with respx.mock(assert_all_called=False) as router:
        # Arrange
        router.post(GRAPHQL).mock(return_value=candidate_page(candidate(sourceProject=source_project)))
        router.get(discussions_url()).mock(return_value=rest_page(discussion(note(1), individual=True)))
        events = router.get(EVENTS).mock(return_value=rest_page())
        author_events = router.get(AUTHOR_EVENTS).mock(return_value=rest_page())

        # Act
        result = await call_tool(TOOL, ARGS)

        # Assert
        assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tpush_events_unavailable"}
        assert not events.called
        assert not author_events.called


@respx.mock
async def test_cursor_resumes_after_skipping_own_and_unreviewed_merge_requests(gitlab_env):
    """An empty candidate page still returns a cursor and does not fetch unnecessary REST data."""
    # Arrange
    graphql = respx.post(GRAPHQL).mock(
        side_effect=[
            candidate_page(candidate(3, author_id=REVIEWER), candidate(2, sourceProjectId=82), next_cursor="gitlab-2"),
            candidate_page(candidate()),
        ],
    )
    # No discussions route for the self-authored MR and no events route for the unreviewed MR.
    unreviewed = respx.get(discussions_url(2)).mock(
        return_value=rest_page(
            discussion(note(1, system=True), individual=True),
            discussion(note(2, REPLY_AT, author_id=AUTHOR), individual=True),
        ),
    )
    respx.get(discussions_url()).mock(return_value=rest_page(discussion(note(3), individual=True)))
    events = respx.get(EVENTS).mock(return_value=rest_page(push(LATER)))

    # Act
    async with Client(mcp) as client:
        first = await call_tool(TOOL, ARGS, client=client)
        cursor = first["next_cursor"]
        assert isinstance(cursor, str)
        assert cursor
        assert first == EMPTY_QUEUE | {"next_cursor": cursor}
        assert graphql.call_count == 1
        assert unreviewed.call_count == 1
        assert not events.called
        second = await call_tool(TOOL, ARGS | {"cursor": cursor}, client=client)

    # Assert
    requests = [json.loads(call.request.content) for call in graphql.calls]
    assert [request["variables"] for request in requests] == [
        {"fullPath": PROJECT, "first": 10, "after": None},
        {"fullPath": PROJECT, "first": 10, "after": "gitlab-2"},
    ]
    query = " ".join(requests[0]["query"].split())
    assert "currentUser" in query
    assert "project(fullPath: $fullPath)" in query
    assert "mergeRequests(state: opened, sort: CREATED_DESC, first: $first, after: $after)" in query
    assert "sourceProjectId" in query
    assert "sourceBranch" in query
    assert "sourceProject{userPermissions{downloadCode}}" in "".join(query.split())
    assert events.call_count == 1
    assert second == EMPTY_QUEUE | {"matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse\t{LATER}\t\t"}
