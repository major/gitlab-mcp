"""Behavior of the authenticated author's review inbox."""

import json

import httpx
import pytest
import respx
from fastmcp.exceptions import ToolError

from gitlab_mcp.common import MAX_PAGES
from mcp_helpers import call_tool

GRAPHQL = "https://gitlab.example.com/api/graphql"


def mr(iid, total, resolved, users):
    """Build a candidate from a distinct project."""
    return {
        "iid": str(iid),
        "project": {"fullPath": f"group/p{iid}"},
        "title": f"Title {iid}",
        "webUrl": f"https://gitlab.example.com/group/p{iid}/-/merge_requests/{iid}",
        "resolvableDiscussionsCount": total,
        "resolvedDiscussionsCount": resolved,
        "userDiscussionsCount": users,
    }


def discussions(nodes, cursor=None):
    """Return one discussion page with note counts but no bodies."""
    return {
        "data": {
            "project": {
                "mergeRequest": {
                    "discussions": {"nodes": nodes, "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor}}
                }
            }
        }
    }


def note(*, system=False, count=1, resolvable=False):
    """Describe a discussion and its first note."""
    return {"resolvable": resolvable, "resolved": resolvable, "notes": {"count": count, "nodes": [{"system": system}]}}


@respx.mock
async def test_authored_open_feedback(gitlab_env):
    """Return only proven matches, paging past system, replied, and resolved notes."""
    # Arrange
    candidates = {
        "nodes": [mr(1, 2, 1, 2), mr(2, 1, 1, 1), mr(3, 0, 0, 1), mr(4, 1, 1, 2)],
        "pageInfo": {"hasNextPage": True, "endCursor": "more"},
    }
    pages = [
        {"data": {"currentUser": {"authoredMergeRequests": candidates}}},
        discussions([note(count=2)]),
        discussions([note(system=True), note(resolvable=True)], "later"),
        discussions([note()]),
    ]
    route = respx.post(GRAPHQL).mock(side_effect=[httpx.Response(200, json=p) for p in pages])

    # Act
    result = await call_tool("unresolved-merge-requests", {"cursor": "start"})

    # Assert
    requests = [json.loads(call.request.content) for call in route.calls]
    assert "currentUser" in requests[0]["query"]
    assert "authoredMergeRequests(state: opened" in requests[0]["query"]
    assert requests[0]["variables"]["after"] == "start"
    assert [r["variables"]["iid"] for r in requests[1:]] == ["3", "4", "4"]
    assert requests[-1]["variables"]["after"] == "later"
    assert result["merge_requests"].splitlines() == [
        "web_url\ttitle\treason",
        f"{mr(1, 2, 1, 2)['webUrl']}\tTitle 1\topen_thread",
        f"{mr(4, 1, 1, 2)['webUrl']}\tTitle 4\tunanswered_comment",
    ]
    assert result["next_cursor"] == "more"


@respx.mock
async def test_incomplete_discussion_scans_are_not_silent(gitlab_env):
    """Distinguish an inaccessible MR and a capped scan from confirmed matches or nonmatches."""
    # Arrange
    candidates = [mr(1, None, None, None), mr(2, 0, 0, 1), mr(3, None, None, None)]
    page = {"nodes": candidates, "pageInfo": {"hasNextPage": False}}
    pages = [
        {"data": {"currentUser": {"authoredMergeRequests": page}}},
        {"data": {"project": None}},
        *(discussions([note(count=2)], f"next-{i}") for i in range(MAX_PAGES)),
        discussions([note(resolvable=True) | {"resolved": False}]),
    ]
    respx.post(GRAPHQL).mock(side_effect=[httpx.Response(200, json=p) for p in pages])

    # Act
    result = await call_tool("unresolved-merge-requests")

    # Assert
    assert result["unchecked_urls"] == [m["webUrl"] for m in candidates[:2]]
    assert result["merge_requests"].splitlines()[1:] == [f"{candidates[-1]['webUrl']}\tTitle 3\topen_thread"]
    assert "next_cursor" not in result


@respx.mock
async def test_missing_identity(gitlab_env):
    """An anonymous call must not look like a successful empty search."""
    respx.post(GRAPHQL).mock(return_value=httpx.Response(200, json={"data": {"currentUser": None}}))
    with pytest.raises(ToolError, match="authenticated GitLab user"):
        await call_tool("unresolved-merge-requests")
