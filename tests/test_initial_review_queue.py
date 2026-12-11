"""Behavioral tests for the initial merge request review queue 🧪."""

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import TextContent

from gitlab_mcp import mcp
from gitlab_mcp.common import MAX_PAGES
from mcp_helpers import call_tool, call_tool_result

TOOL = "list_initial_review_queue"
GITLAB = "https://gitlab.example.com"
GRAPHQL = f"{GITLAB}/api/graphql"
PROJECT = "group/subgroup/project"
ARGS = {"project": PROJECT}
WEB_URL = f"{GITLAB}/{PROJECT}/-/merge_requests"
NOTES_PATH = f"/api/v4/projects/{quote(PROJECT, safe='')}/merge_requests"
USER_ID = 42
CONTRIBUTOR_ID = 17
CANDIDATE_PAGE_SIZE = 10
MATCHES = "iid\ttitle\tauthor\tweb_url\tdraft"
UNCHECKED = "iid\tweb_url\treason"
EMPTY_QUEUE = {"matches": MATCHES, "unchecked": UNCHECKED, "next_cursor": None}


def make_node(iid: int, *, author_id: int | None = CONTRIBUTOR_ID, draft: bool = False) -> dict[str, Any]:
    """Build a GitLab GraphQL merge request node, including a nullable author."""
    username = "reviewer-renamed" if author_id == USER_ID else "contributor"
    return {
        "iid": str(iid),
        "title": f"MR {iid}",
        "author": None if author_id is None else {"id": f"gid://gitlab/User/{author_id}", "username": username},
        "webUrl": f"{WEB_URL}/{iid}",
        "draft": draft,
    }


def make_page(*nodes: dict[str, Any], next_cursor: str | None = None, **overrides: Any) -> httpx.Response:
    """Wrap nodes and pagination in a GraphQL response with the authenticated identity."""
    data = {
        "currentUser": {"id": f"gid://gitlab/User/{USER_ID}"},
        "project": {
            "mergeRequests": {
                "nodes": list(nodes),
                "pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor},
            },
        },
    }
    return httpx.Response(200, json={"data": data | overrides})


def make_note(note_id: int, body: str, *, author_id: int = USER_ID, **metadata: Any) -> dict[str, Any]:
    """Build a flat REST note with a numeric GitLab author ID."""
    return {"id": note_id, "body": body, "author": {"id": author_id}, "system": False} | metadata


def notes_url(iid: int) -> str:
    """Return the flat notes endpoint for one merge request."""
    return f"{GITLAB}{NOTES_PATH}/{iid}/notes"


def notes_page(body: Any, *, next_page: str | None = "") -> httpx.Response:
    """Wrap a notes payload, distinguishing an absent header from an empty one."""
    headers = {} if next_page is None else {"X-Next-Page": next_page}
    return httpx.Response(200, json=body, headers=headers)


@respx.mock
async def test_queue_checks_open_candidates_and_keeps_unchecked_separate(gitlab_env):
    """Exclude self-authored MRs, ignore system actions, and isolate an incomplete read."""
    # Arrange
    graphql = respx.post(GRAPHQL).mock(
        return_value=make_page(
            make_node(8, author_id=USER_ID),
            make_node(7, draft=True),
            make_node(6),
            make_node(5),
            make_node(4, author_id=None),
        ),
    )
    draft = respx.get(notes_url(7)).mock(
        return_value=notes_page(
            [
                make_note(1, "approved this merge request", system=True),
                make_note(2, "requested review from @reviewer-renamed", system=True),
                make_note(3, "Ready for review", author_id=CONTRIBUTOR_ID),
            ]
        ),
    )
    failed = respx.get(notes_url(6)).mock(side_effect=[notes_page([], next_page="2"), httpx.Response(403)])
    regular = respx.get(notes_url(5)).mock(
        return_value=httpx.Response(
            200,
            json=[],
            headers={"X-Next-Page": "", "X-Page": "1", "X-Total-Pages": "1", "Link": f'<{notes_url(5)}>; rel="first"'},
        ),
    )
    # No routes for the self-authored MR or the MR with no visible author.
    # RESPX fails the call if the tool tries to read their notes.

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert graphql.call_count == 1
    request = json.loads(graphql.calls.last.request.content)
    assert "query InitialReviewQueue(" in request["query"]
    assert "project(fullPath: $fullPath)" in request["query"]
    assert "mergeRequests(state: opened, sort: CREATED_DESC, first: $first, after: $after)" in request["query"]
    assert request["variables"] == {"fullPath": PROJECT, "first": CANDIDATE_PAGE_SIZE, "after": None}
    for route, expected_pages in ((draft, ["1"]), (failed, ["1", "2"]), (regular, ["1"])):
        assert [dict(call.request.url.params) for call in route.calls] == [
            {"page": page, "per_page": "50", "sort": "asc", "order_by": "created_at"} for page in expected_pages
        ]
    assert draft.calls.last.request.url.raw_path.partition(b"?")[0] == f"{NOTES_PATH}/7/notes".encode()
    assert result == {
        "matches": f"{MATCHES}\n7\tMR 7\tcontributor\t{WEB_URL}/7\ttrue\n5\tMR 5\tcontributor\t{WEB_URL}/5\tfalse",
        "unchecked": f"{UNCHECKED}\n6\t{WEB_URL}/6\tnotes_unavailable\n4\t{WEB_URL}/4\tauthor_unavailable",
        "next_cursor": None,
    }


@pytest.mark.parametrize(
    ("metadata", "later_page"),
    [
        pytest.param({"type": None}, False, id="plain"),
        pytest.param({"type": "DiffNote", "resolvable": True, "resolved": False}, False, id="diff"),
        pytest.param(
            {"type": "DiscussionNote", "resolvable": True, "resolved": True, "position": None},
            True,
            id="resolved-reply-on-page-two",
        ),
    ],
)
@respx.mock
async def test_human_notes_exclude_even_resolved_replies(gitlab_env, metadata, later_page):
    """A human note by the authenticated user excludes the MR without exposing the note."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=make_page(make_node(1)))
    body = "Could you add a test for this case?"
    notes = [make_note(15, body, **metadata)]
    if later_page:
        notes.insert(0, make_note(14, "Is this case covered?", author_id=CONTRIBUTOR_ID, **metadata))
    matching_page = notes_page(notes, next_page="3" if later_page else "2")
    pages = [notes_page([], next_page="2"), matching_page] if later_page else [matching_page]
    route = respx.get(notes_url(1)).mock(side_effect=pages)

    # Act
    result = await call_tool_result(TOOL, ARGS)

    # Assert
    assert [call.request.url.params["page"] for call in route.calls] == (["1", "2"] if later_page else ["1"])
    assert result.structured_content == EMPTY_QUEUE
    assert all(body not in block.text for block in result.content if isinstance(block, TextContent))


@pytest.mark.parametrize(
    ("body", "next_page", "reason"),
    [
        pytest.param([], None, "notes_unavailable", id="missing-next-header"),
        pytest.param([], "unknown", "notes_unavailable", id="invalid-next-header"),
        pytest.param([], "3", "invalid_note_pagination", id="skips-page-two"),
        pytest.param({}, "", "invalid_note_data", id="notes-not-a-list"),
        pytest.param(
            [{"system": "false", "author": {"id": USER_ID}}], "", "invalid_note_data", id="non-boolean-system"
        ),
        pytest.param([{"system": False, "author": {"id": True}}], "", "invalid_note_data", id="non-numeric-author"),
    ],
)
@respx.mock
async def test_incomplete_note_data_never_counts_as_unreviewed(gitlab_env, body, next_page, reason):
    """Refuse to infer an empty review history from invalid note data or pagination."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=make_page(make_node(1)))
    route = respx.get(notes_url(1)).mock(return_value=notes_page(body, next_page=next_page))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert route.call_count == 1
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\t{reason}"}


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"X-Page": "2"}, id="unexpected-page"),
        pytest.param({"X-Page": "1", "X-Total-Pages": "2"}, id="total-shows-more-pages"),
        pytest.param({"Link": f'<{notes_url(1)}?page=2>; rel="next"'}, id="link-shows-more-pages"),
        pytest.param({"Link": f'<{notes_url(1)}?page=2>; rel="NEXT alternate"'}, id="link-with-multiple-relations"),
    ],
)
@respx.mock
async def test_conflicting_pagination_never_confirms_a_match(gitlab_env, headers):
    """Do not accept an empty next-page header if other metadata contradicts it."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=make_page(make_node(1)))
    respx.get(notes_url(1)).mock(return_value=httpx.Response(200, json=[], headers={"X-Next-Page": ""} | headers))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert result == EMPTY_QUEUE | {"unchecked": f"{UNCHECKED}\n1\t{WEB_URL}/1\tnotes_unavailable"}


@pytest.mark.parametrize("more_notes", [False, True])
@respx.mock
async def test_note_page_cap_applies_to_each_merge_request(gitlab_env, more_notes):
    """An MR can finish on its last allowed page without using another MR's budget."""
    # Arrange
    respx.post(GRAPHQL).mock(return_value=make_page(make_node(1), make_node(2)))
    route = respx.get(notes_url(1)).mock(
        side_effect=[
            *(notes_page([], next_page=str(page + 1)) for page in range(1, MAX_PAGES)),
            notes_page([], next_page=str(MAX_PAGES + 1) if more_notes else ""),
        ],
    )
    second = respx.get(notes_url(2)).mock(return_value=notes_page([]))

    # Act
    result = await call_tool(TOOL, ARGS)

    # Assert
    assert [call.request.url.params["page"] for call in route.calls] == [str(page) for page in range(1, MAX_PAGES + 1)]
    assert second.calls.last.request.url.params["page"] == "1"
    first_match = "" if more_notes else f"\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse"
    first_unchecked = f"\n1\t{WEB_URL}/1\tnote_page_limit" if more_notes else ""
    assert result == {
        "matches": f"{MATCHES}{first_match}\n2\tMR 2\tcontributor\t{WEB_URL}/2\tfalse",
        "unchecked": f"{UNCHECKED}{first_unchecked}",
        "next_cursor": None,
    }


@respx.mock
async def test_cursor_resumes_after_empty_results_and_reaches_candidate_101(gitlab_env):
    """Advance one candidate page per call even when the first 100 MRs produce no matches."""
    # Arrange
    page_starts = range(101, 1, -CANDIDATE_PAGE_SIZE)
    pages = [
        make_page(
            *(make_node(iid, author_id=USER_ID) for iid in range(top_iid, top_iid - CANDIDATE_PAGE_SIZE, -1)),
            next_cursor=f"gitlab-{top_iid}",
        )
        for top_iid in page_starts
    ]
    graphql = respx.post(GRAPHQL).mock(side_effect=[*pages, make_page(make_node(1))])
    notes = respx.get(notes_url(1)).mock(return_value=notes_page([]))

    # Act
    arguments = dict(ARGS)
    async with Client(mcp) as client:
        for page in range(1, len(pages) + 1):
            result = await call_tool(TOOL, arguments, client=client)
            cursor = result["next_cursor"]
            # Each zero-match result must hand back control with a continuation.
            assert isinstance(cursor, str)
            assert cursor
            assert result == EMPTY_QUEUE | {"next_cursor": cursor}
            assert graphql.call_count == page
            assert not notes.called
            arguments["cursor"] = cursor
        result = await call_tool(TOOL, arguments, client=client)

    # Assert
    variables = [json.loads(call.request.content)["variables"] for call in graphql.calls]
    assert [item["after"] for item in variables] == [None, *(f"gitlab-{top_iid}" for top_iid in page_starts)]
    assert all(item["fullPath"] == PROJECT for item in variables)
    assert notes.call_count == 1
    assert result == EMPTY_QUEUE | {"matches": f"{MATCHES}\n1\tMR 1\tcontributor\t{WEB_URL}/1\tfalse"}


@respx.mock
async def test_cursor_cannot_be_reused_for_another_project(gitlab_env):
    """Reject a continuation from another project without querying GitLab for it."""
    # Arrange
    graphql = respx.post(GRAPHQL).mock(return_value=make_page(make_node(1, author_id=USER_ID), next_cursor="gitlab-1"))
    first = await call_tool(TOOL, ARGS)
    cursor = first["next_cursor"]
    assert isinstance(cursor, str)
    assert cursor

    # Act / Assert
    with pytest.raises(ToolError):
        await call_tool(TOOL, {"project": "other/project", "cursor": cursor})
    assert graphql.call_count == 1


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"currentUser": None}, id="missing-user"),
        pytest.param({"currentUser": {"id": "gid://gitlab/Project/42"}}, id="invalid-user-id"),
        pytest.param({"project": None}, id="missing-or-denied-project"),
        pytest.param(
            {"project": {"mergeRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}}},
            id="missing-project-continuation",
        ),
    ],
)
@respx.mock
async def test_incomplete_graphql_data_is_a_tool_error(gitlab_env, overrides):
    """Do not report a complete queue if GitLab did not identify the caller or supply a valid project page."""
    # Arrange
    graphql = respx.post(GRAPHQL).mock(return_value=make_page(make_node(1), **overrides))

    # Act / Assert
    with pytest.raises(ToolError):
        await call_tool(TOOL, ARGS)
    assert graphql.call_count == 1
