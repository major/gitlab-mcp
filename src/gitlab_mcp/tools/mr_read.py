"""Merge request read tools: list, merge train, and status views 🔀."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Annotated, Any, Literal
from urllib.parse import quote

import regex
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
lazy from fastmcp import Context

from gitlab_mcp.app import get_client, mcp
from gitlab_mcp.ci_common import numeric_gid
from gitlab_mcp.common import (
    GRAPHQL_MR_CHUNK,
    MAX_BATCH_MERGE_REQUESTS,
    MAX_PAGES,
    Iid,
    PositiveIid,
    Project,
    bare_id,
    decode_cursor,
    encode_cursor,
    is_int_at_least,
    lower_or_empty,
    page_text,
)
from gitlab_mcp.description_sections import (
    DescriptionSection,
    find_description_lines,
    focused_description,
    validate_focus_options,
)
from gitlab_mcp.errors import InvalidCursorError, ProjectNotFoundError
from gitlab_mcp.mr_common import (
    ThreadIndex,
    ThreadRef,
    author_display,
    diff_refs_head_sha,
    fetch_blockers,
    fetch_merge_request,
    mr_rest_path,
    needs_mr_pipeline,
    position_fields,
)
from gitlab_mcp.re_review import ReviewTarget, SourceBranch, check_re_review
lazy from gitlab_mcp.client import GitLabClient

# One request per page. `open_threads` is computed from the two counts.
MERGE_REQUESTS_QUERY = """
query(
  $fullPath: ID!, $state: MergeRequestState, $authorUsername: String, $search: String,
  $createdAfter: Time, $updatedAfter: Time, $targetBranches: [String!],
  $includeSourceBranch: Boolean!, $includeTargetBranch: Boolean!, $includeLabels: Boolean!, $includeCreatedAt: Boolean!,
  $first: Int!, $after: String
) {
  project(fullPath: $fullPath) {
    mergeRequests(
      state: $state, authorUsername: $authorUsername, search: $search,
      createdAfter: $createdAfter, updatedAfter: $updatedAfter, targetBranches: $targetBranches,
      first: $first, after: $after, sort: UPDATED_DESC
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        iid title state draft updatedAt
        createdAt @include(if: $includeCreatedAt)
        sourceBranch @include(if: $includeSourceBranch)
        targetBranch @include(if: $includeTargetBranch)
        labels(first: 100) @include(if: $includeLabels) {
          nodes { title }
          pageInfo { hasNextPage }
        }
        author { username }
        approved
        approvedBy { nodes { username } }
        resolvableDiscussionsCount resolvedDiscussionsCount
      }
    }
  }
}
"""

AUTHORED_OPEN_QUERY = """
query($after: String) {
  currentUser {
    authoredMergeRequests(state: opened, includeArchived: true, first: 10, after: $after) {
      nodes {
        iid title webUrl project { fullPath }
        resolvableDiscussionsCount resolvedDiscussionsCount userDiscussionsCount
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

FEEDBACK_DISCUSSIONS_QUERY = """
query($fullPath: ID!, $iid: String!, $after: String) {
  project(fullPath: $fullPath) {
    mergeRequest(iid: $iid) {
      discussions(first: 100, after: $after) {
        nodes { resolvable resolved notes(first: 1) { count nodes { system } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

INITIAL_REVIEW_QUEUE_TOOL = "list_initial_review_queue"
RE_REVIEW_QUEUE_TOOL = "list_re_review_queue"
REVIEW_QUEUE_CANDIDATE_LIMIT = 10
INITIAL_REVIEW_NOTES_PER_PAGE = 50
INITIAL_REVIEW_NOTE_BYTE_LIMIT = 2 * 1024 * 1024
INITIAL_REVIEW_QUEUE_QUERY = """
query InitialReviewQueue($fullPath: ID!, $first: Int!, $after: String) {
  currentUser { id }
  project(fullPath: $fullPath) {
    mergeRequests(state: opened, sort: CREATED_DESC, first: $first, after: $after) {
      nodes { iid title author { id username } webUrl draft }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

RE_REVIEW_QUEUE_QUERY = """
query ReReviewQueue($fullPath: ID!, $first: Int!, $after: String) {
  currentUser { id }
  project(fullPath: $fullPath) {
    mergeRequests(state: opened, sort: CREATED_DESC, first: $first, after: $after) {
      nodes {
        iid title author { id username } webUrl draft sourceProjectId sourceBranch
        sourceProject { userPermissions { downloadCode } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# One merge request with its status facts and the first page of discussions.
MERGE_REQUEST_QUERY = """
query(
  $fullPath: ID!, $iid: String!, $includeLabels: Boolean!, $includeThreads: Boolean!, $includeCommits: Boolean!
) {
  project(fullPath: $fullPath) {
    mergeRequest(iid: $iid) {
      # Always fetched so issue keys can scan it; the text is only returned on opt-in. 🔑
      iid title description state draft sourceBranch targetBranch createdAt
      labels(first: 100) @include(if: $includeLabels) {
        nodes { title }
        pageInfo { hasNextPage }
      }
      commits(first: 50) @include(if: $includeCommits) {
        nodes { sha title }
        pageInfo { hasNextPage }
      }
      author { id username }
      mergedAt mergeUser { username }
      diffRefs { headSha }
      detailedMergeStatus shouldBeRebased conflicts
      approved approvedBy { nodes { username } }
      reviewers { nodes { username mergeRequestInteraction { reviewState } } }
      headPipeline { status id sha mergeRequestEventType }
      autoMergeStrategy
      diffStatsSummary { additions deletions fileCount }
      resolvableDiscussionsCount resolvedDiscussionsCount userDiscussionsCount
      discussions(first: 100) @include(if: $includeThreads) {
        pageInfo { hasNextPage }
        nodes {
          id resolvable resolved
          notes(first: 1) {
            count
            nodes { system author { username bot name id } position { oldPath newPath oldLine newLine } }
          }
        }
      }
    }
  }
}
"""

# Status rechecks need no detail metadata or discussion bodies.
MERGE_REQUEST_STATUS_QUERY = """
query($fullPath: ID!, $iid: String!, $includePipelineStages: Boolean!) {
  project(fullPath: $fullPath) {
    mergeRequest(iid: $iid) {
      iid title state sourceBranch
      diffRefs { headSha }
      headPipeline {
        status id sha
        stages(first: 100) @include(if: $includePipelineStages) {
          nodes { name status }
          pageInfo { hasNextPage }
        }
      }
      detailedMergeStatus approved resolvableDiscussionsCount resolvedDiscussionsCount
    }
  }
}
"""

# Continuation pages need no status or discussion data.
MERGE_REQUEST_DESCRIPTION_QUERY = """
query($fullPath: ID!, $iid: String!) {
  project(fullPath: $fullPath) {
    mergeRequest(iid: $iid) { description }
  }
}
"""

# Shared fields for compact batch lookups. Keep discussion, reviewer, and change data out. 📦
COMPACT_MERGE_REQUEST_FRAGMENT = """
fragment CompactMergeRequest on MergeRequest {
  iid title description @include(if: $includeDescription) state draft sourceBranch targetBranch
  updatedAt @include(if: $includeActivity)
  author { username }
  mergedAt mergeUser { username }
  diffRefs { headSha }
  detailedMergeStatus shouldBeRebased conflicts
  approved approvedBy { nodes { username } }
  headPipeline { status }
}
"""

# One active train and one page of its active cars per request, limiting nested overfetch.
# GraphQL's car index includes historical cars, so positions come from active car order instead.
MERGE_TRAIN_QUERY = """
query($fullPath: ID!, $targetBranches: [String!], $after: String, $carAfter: String, $first: Int!) {
  project(fullPath: $fullPath) {
    mergeTrains(status: ACTIVE, targetBranches: $targetBranches, first: 1, after: $after) {
      nodes {
        targetBranch
        cars(activityStatus: ACTIVE, first: $first, after: $carAfter) {
          nodes {
            status
            mergeRequest { iid title author { username } }
            pipeline { id status }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# The lowercased detailed merge status of an MR that GitLab reports as blocked.
BLOCKED_STATUS = "blocked_status"

# Long descriptions are cut to keep one tool result small. The flag tells the agent it was cut.
DESCRIPTION_CAP = 4000
# 📑 get_merge_request callers may ask for a bigger page, so a long templated description fits in one call.
DESCRIPTION_PAGE_MAX = 12000
# Default issue-key parsing uses fixed stdlib patterns; custom patterns have separate limits below.
ISSUE_KEY_CAP = 100
ISSUE_KEY_PREFIX_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
ISSUE_KEY_PATTERN = re.compile(r"\b([A-Z][A-Z0-9_]{0,31}-[0-9]+)\b")
# Advisory IDs like CVE-2024-1, DSA-5432-1, and RHSA-2026:1234 continue past a key-shaped prefix. 🛡️
ID_CONTINUATION_PATTERN = re.compile(r"[-:][0-9]+\b")
# Caller-authored regexes have bounded scans and matches. The timeout limits matching, not pattern compilation.
ISSUE_KEY_SCAN_CAP = 65_536
ISSUE_KEY_MAX_LENGTH = 256
ISSUE_KEY_MATCH_TIMEOUT = 0.05
# The open-thread list is capped. Counts stay exact, and `index_complete` says whether the list is whole.
THREAD_INDEX_CAP = 20
# Opt-in stage summaries use one bounded connection, never job scans or continuation reads.
PIPELINE_STAGES_CAP = 100

# A Literal is sent to the agent as an enum, so this type replaces a separate
# "list states" tool.
MergeRequestState = Literal["opened", "closed", "locked", "merged", "all"]

# Resource events, each with the activity kind it feeds. GitLab lists each list oldest first. 📜
EventKind = Literal["label", "state", "milestone"]
ACTIVITY_EVENT_READS: tuple[tuple[str, EventKind], ...] = (
    ("resource_label_events", "label"),
    ("resource_state_events", "state"),
    ("resource_milestone_events", "milestone"),
)
# GitLab sends only "add" or "remove" for label and milestone events.
ACTIVITY_VERBS = {"add": "added", "remove": "removed"}
# System note text in last_activity is cut to this length, ellipsis included.
ACTIVITY_SUMMARY_CAP = 80

# Column order of the TSV output. Every row has every column, so agents
# never have to guess whether a missing key means "empty" or "not sent".
TSV_COLUMNS = ("iid", "title", "author", "state", "draft", "approved", "approved_by", "open_threads", "updated")


class MergeRequestSummary(BaseModel):
    """One merge request row, with every field the TSV output needs.

    Values are kept as-is here. `_to_tsv` turns them into cells.
    """

    iid: int
    title: str
    source_branch: str | None = None
    target_branch: str | None = None
    labels: list[str] = Field(default_factory=list)
    labels_truncated: bool = False
    author: str | None  # Null when the author was deleted or banned.
    state: str
    draft: bool
    approved: bool
    approved_by: list[str]
    open_threads: int
    updated: str  # Date only, YYYY-MM-DD.
    created_at: str | None = None  # Date only, YYYY-MM-DD, when requested.


class MergeRequestList(BaseModel):
    """A page of merge requests."""

    web_url_prefix: str = Field(description="Append an iid to get the MR link.")
    merge_requests: str = Field(
        description=(
            "TSV with a header row. Columns: iid, title, author, state, draft, approved, "
            "approved_by, open_threads, updated. approved_by is comma-separated usernames. "
            "An empty cell means none. Booleans are true/false. source_branch, target_branch, labels, and created_at "
            "are appended only when asked, in that order. created_at is a date in YYYY-MM-DD format; "
            "labels is a JSON array in one cell, and labels_complete reports whether all returned labels were included."
        ),
    )
    has_more: bool
    labels_complete: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class FeedbackInbox(BaseModel):
    """One page of confirmed matches from the authenticated user's open MRs."""

    merge_requests: str = Field(description="TSV: web_url, title, and one reason the MR matched.")
    next_cursor: str | None = Field(default=None, exclude_if=lambda v: v is None)
    unchecked_urls: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)


class InitialReviewQueue(BaseModel):
    """One page of confirmed and unchecked initial review candidates."""

    matches: str = Field(description="TSV with headers iid, title, author, web_url, and draft (true or false).")
    unchecked: str = Field(description="TSV with headers iid, web_url, and reason for incomplete checks.")
    next_cursor: str | None = Field(description="Pass back unchanged for the same project, even with no matches.")


class ReReviewQueue(BaseModel):
    """One page of confirmed and unchecked re-review candidates."""

    matches: str = Field(
        description=(
            "TSV with headers iid, title, author, web_url, draft, author_push_at, author_reply_at, "
            "and author_reply_url. Only proven activity after the review is filled in."
        ),
    )
    unchecked: str = Field(description="TSV with headers iid, web_url, and reason for incomplete checks.")
    next_cursor: str | None = Field(description="Pass back unchanged for the same project, even with no matches.")


@dataclass(frozen=True)
class _ReviewCandidate:
    """Validated merge request display fields and its author, if identifiable."""

    iid: int
    title: str
    username: str | None
    web_url: str
    draft: bool
    author_id: int | None
    source: SourceBranch | None


class MergeTrainList(BaseModel):
    """A page of active merge train entries."""

    web_url_prefix: str = Field(description="Append an iid to get the MR link.")
    entries: str = Field(
        description=(
            "TSV with a header row. Columns: target_branch, position, iid, title, author, status, "
            "pipeline_id, pipeline_status. Empty cells mean unknown or none."
        ),
    )
    has_more: bool


class Reviewer(BaseModel):
    """A requested reviewer."""

    username: str
    review_state: str = Field(default="", exclude_if=lambda v: not v)  # Lowercased, like "reviewed".


class DiffSummary(BaseModel):
    """Diff size totals."""

    files: int
    additions: int
    deletions: int


class MergeRequestDetail(BaseModel):
    """One merge request's status facts."""

    iid: int
    title: str
    state: str
    draft: bool = Field(default=False, exclude_if=lambda v: not v)
    author: str = Field(default="", exclude_if=lambda v: not v)
    author_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    labels: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    labels_truncated: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    commits: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    commits_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    created_at: str | None = Field(
        default=None,
        description="Creation date in YYYY-MM-DD format, when available.",
        exclude_if=lambda value: value is None,
    )
    merged_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    merged_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    source_branch: str
    target_branch: str
    head_sha: str = Field(default="", exclude_if=lambda v: not v)
    description: str = Field(default="", exclude_if=lambda v: not v)
    description_truncated: bool = Field(default=False, exclude_if=lambda v: not v)
    next_description_offset: int | None = Field(default=None, exclude_if=lambda value: value is None)
    description_hash: str | None = Field(default=None, exclude_if=lambda value: value is None)
    headings: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)  # headings_only=true
    sections: list[DescriptionSection] | None = Field(default=None, exclude_if=lambda value: value is None)
    find_matches: str = Field(default="", exclude_if=lambda value: not value)
    find_missing: list[str] | None = Field(default=None, exclude_if=lambda value: not value)
    find_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    issue_keys: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_keys_truncated: bool | None = Field(
        default=None,
        description="True when the result cap, custom scan cap, or custom match-length cap excludes keys.",
        exclude_if=lambda value: value is None,
    )
    merge_status: str = Field(default="", exclude_if=lambda v: not v)  # GitLab's detailed status.
    should_be_rebased: bool = Field(default=False, exclude_if=lambda v: not v)
    conflicts: bool = Field(default=False, exclude_if=lambda v: not v)
    approved: bool
    approved_by: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    reviewers: list[Reviewer] = Field(default_factory=list, exclude_if=lambda v: not v)
    pipeline_status: str = Field(default="", exclude_if=lambda v: not v)  # Head pipeline, lowercased.
    pipeline_sha: str = Field(
        default="",
        description=(
            "Commit SHA tested by the head pipeline; merged-results and merge train pipelines may test a merge commit."
        ),
        exclude_if=lambda value: not value,
    )
    pipeline_event_type: str = Field(
        default="",
        description="merged_result, merge_train, or detached. Left out for branch pipelines.",
        exclude_if=lambda value: not value,
    )
    latest_pipeline_id: int | None = Field(
        default=None,
        description="Numeric ID of the merge request's head pipeline.",
        exclude_if=lambda value: value is None,
    )
    needs_mr_pipeline: bool = Field(
        default=False,
        description=(
            "True when an open MR waits for CI (ci_must_pass) but has no head pipeline, often after a retarget. "
            "Start a merge request pipeline, not a branch pipeline. Left out when false."
        ),
        exclude_if=lambda value: not value,
    )
    failed_jobs: str = Field(default="", exclude_if=lambda value: not value)
    jobs_complete: bool = Field(default=True, exclude_if=lambda value: value)
    auto_merge_strategy: str = Field(default="", exclude_if=lambda v: not v)
    blocked_by: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)  # Blocked MRs only.
    hidden_blockers: int = Field(default=0, exclude_if=lambda v: not v)  # Blockers the token cannot see.
    commits_behind: int | None = Field(default=None, exclude_if=lambda value: value is None)  # Open MRs, when asked.
    changes: DiffSummary | None = Field(default=None, exclude_if=lambda v: v is None)
    open_thread_count: int | None = Field(
        default=None,
        description="Resolvable discussions minus resolved discussions.",
        exclude_if=lambda value: value is None,
    )
    resolved_thread_count: int | None = Field(
        default=None,
        description="GitLab's resolved discussion count.",
        exclude_if=lambda value: value is None,
    )
    comment_thread_count: int = Field(
        default=0,
        description="Comment-only threads that cannot be resolved. Left out when 0.",
        exclude_if=lambda value: not value,
    )
    threads: ThreadIndex | None = Field(default=None, exclude_if=lambda value: value is None)


class MergeRequestStatus(BaseModel):
    """Required compact status facts for a merge request recheck."""

    iid: int
    title: str
    state: str
    source_branch: str
    head_sha: str
    pipeline_status: str
    latest_pipeline_id: int | None
    pipeline_sha: str
    merge_status: str
    approved: bool
    open_thread_count: int
    pipeline_stages: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Opt-in TSV: name, status. Pipeline order, lowercase raw statuses, empty cells for unknown values.",
    )
    pipeline_stages_complete: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "All stage data was available, not CI success. No head pipeline means a header-only complete table."
        ),
    )


class MergeRequestDescriptionPage(BaseModel):
    """A description-only continuation page with the hash of the full description."""

    model_config = ConfigDict(extra="forbid")

    iid: int
    description: str = Field(default="", exclude_if=lambda value: not value)
    description_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    next_description_offset: int | None = Field(default=None, exclude_if=lambda value: value is None)
    description_hash: str


# FastMCP otherwise wraps an inferred union in a `result` property.
GET_MERGE_REQUEST_OUTPUT_SCHEMA = {
    "type": "object",
    **TypeAdapter(MergeRequestDetail | MergeRequestDescriptionPage | MergeRequestStatus).json_schema(
        mode="serialization"
    ),
}


class Activity(BaseModel):
    """The newest comment, system note, or label, state, or milestone change on a merge request."""

    at: str
    by: str = Field(default="", exclude_if=lambda v: not v)  # Empty when the user was deleted or banned.
    kind: Literal["comment", "system"] | EventKind
    summary: str


class CompactMergeRequest(BaseModel):
    """One merge request's compact status facts, without reviewers or threads."""

    iid: int
    title: str
    state: str
    draft: bool = Field(default=False, exclude_if=lambda v: not v)
    author: str = Field(default="", exclude_if=lambda v: not v)
    merged_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    merged_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    source_branch: str
    target_branch: str
    head_sha: str = Field(default="", exclude_if=lambda v: not v)
    merge_status: str = Field(default="", exclude_if=lambda v: not v)
    should_be_rebased: bool = Field(default=False, exclude_if=lambda v: not v)
    conflicts: bool = Field(default=False, exclude_if=lambda v: not v)
    approved: bool
    approved_by: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    pipeline_status: str = Field(default="", exclude_if=lambda v: not v)
    needs_mr_pipeline: bool = Field(
        default=False,
        description=(
            "True when an open MR waits for CI (ci_must_pass) but has no head pipeline, often after a retarget. "
            "Start a merge request pipeline, not a branch pipeline. Left out when false."
        ),
        exclude_if=lambda value: not value,
    )
    blocked_by: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)  # Blocked MRs only.
    hidden_blockers: int = Field(default=0, exclude_if=lambda v: not v)  # Blockers the token cannot see.
    commits_behind: int | None = Field(default=None, exclude_if=lambda value: value is None)  # Open MRs, when asked.
    updated_at: str | None = Field(default=None, exclude_if=lambda value: value is None)  # UTC, to the second.
    last_pushed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)  # Newest diff version.
    last_activity: Activity | None = Field(default=None, exclude_if=lambda value: value is None)  # Newest activity.
    activity_incomplete: bool = Field(default=False, exclude_if=lambda value: not value)  # A read failed or was cut.
    description: str = Field(default="", exclude_if=lambda v: not v)
    description_truncated: bool = Field(default=False, exclude_if=lambda v: not v)


class MergeRequestBatch(BaseModel):
    """Compact results and the requested IIDs GitLab did not return."""

    merge_requests: list[CompactMergeRequest]
    missing_iids: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)


def _cell(value: object) -> str:
    """Render one value as a TSV cell.

    None becomes an empty cell, booleans become true/false, and lists become
    comma-separated. Tabs and line breaks in text would split the row, so each
    run of them becomes one space. Titles can contain them.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(value)
    return re.sub(r"[\t\r\n]+", " ", str(value))


def _to_tsv(
    mrs: list[MergeRequestSummary],
    *,
    include_source_branch: bool = False,
    include_target_branch: bool = False,
    include_labels: bool = False,
    include_created_at: bool = False,
) -> str:
    """Render merge requests as TSV, appending optional data columns when requested."""
    columns = list(TSV_COLUMNS)
    if include_source_branch:
        columns.append("source_branch")
    if include_target_branch:
        columns.append("target_branch")
    if include_labels:
        columns.append("labels")
    if include_created_at:
        columns.append("created_at")
    lines = ["\t".join(columns)]
    for mr in mrs:
        values = [_cell(getattr(mr, column)) for column in TSV_COLUMNS]
        if include_source_branch:
            values.append(_cell(mr.source_branch))
        if include_target_branch:
            values.append(_cell(mr.target_branch))
        if include_labels:
            # JSON escaping keeps tabs and newlines inside one TSV cell.
            values.append(json.dumps(mr.labels, ensure_ascii=False, separators=(",", ":")))
        if include_created_at:
            values.append(_cell(mr.created_at))
        lines.append("\t".join(values))
    return "\n".join(lines)


def _to_summary(
    node: dict[str, Any],
    *,
    include_source_branch: bool = False,
    include_target_branch: bool = False,
    include_labels: bool = False,
    include_created_at: bool = False,
) -> MergeRequestSummary:
    """Convert one GraphQL merge request node into a summary."""
    # A deleted or banned author comes back as null.
    author = node["author"]
    label_connection = node.get("labels") if include_labels else None
    created_at = node.get("createdAt") if include_created_at else None
    return MergeRequestSummary(
        iid=int(node["iid"]),  # GraphQL sends IIDs as strings.
        title=node["title"],
        source_branch=node.get("sourceBranch") if include_source_branch else None,
        target_branch=node.get("targetBranch") if include_target_branch else None,
        labels=[label["title"] for label in label_connection["nodes"]] if label_connection else [],
        labels_truncated=label_connection["pageInfo"]["hasNextPage"] if label_connection else False,
        author=author["username"] if author else None,
        state=node["state"],
        draft=node["draft"],
        approved=node["approved"],
        approved_by=[user["username"] for user in node["approvedBy"]["nodes"]],
        open_threads=(node["resolvableDiscussionsCount"] or 0) - (node["resolvedDiscussionsCount"] or 0),
        updated=node["updatedAt"][:10],  # ISO 8601 timestamp, keep the date part.
        created_at=created_at[:10] if created_at else None,
    )


def _matches(mr: MergeRequestSummary, approved: bool | None, has_open_threads: bool | None) -> bool:
    """Return True when `mr` passes the client-side filters. `None` means no filter."""
    if approved is not None and mr.approved != approved:
        return False
    return has_open_threads is None or (mr.open_threads > 0) == has_open_threads


def _to_merge_train_entry(target_branch: str, position: int, car: dict[str, Any]) -> str:
    """Render one merge train car as a sanitized TSV row."""
    merge_request = car["mergeRequest"]
    author = merge_request["author"]
    pipeline = car["pipeline"]
    pipeline_id = pipeline["id"] if pipeline else None
    if pipeline_id:
        pipeline_id = pipeline_id.rsplit("/", 1)[-1]
    values = (
        target_branch,
        position,
        merge_request["iid"],
        merge_request["title"],
        author["username"] if author else None,
        lower_or_empty(car["status"]),
        pipeline_id,
        lower_or_empty(pipeline["status"]) if pipeline else "",
    )
    return "\t".join(_cell(value) for value in values)


def _normalize_timestamp(value: str | None, name: str) -> str | None:
    """Validate a timezone-aware ISO 8601 datetime and normalize it to UTC for GraphQL."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except OverflowError, ValueError:
        raise ToolError(  # noqa: TRY003 - the parameter name makes the validation error actionable.
            f"{name} must be a timezone-aware ISO 8601 datetime, such as 2026-10-01T12:30:00Z."
        ) from None
    if "T" not in value.upper() or parsed.utcoffset() is None:
        raise ToolError(  # noqa: TRY003 - the parameter name makes the validation error actionable.
            f"{name} must be a timezone-aware ISO 8601 datetime, such as 2026-10-01T12:30:00Z."
        )
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _discussion_reason(discussion: dict[str, Any]) -> str | None:
    """Identify actionable feedback without fetching note bodies or replies."""
    notes = discussion["notes"]
    if not notes["nodes"] or notes["nodes"][0]["system"]:
        return None
    if discussion["resolvable"]:
        return None if discussion["resolved"] else "open_thread"
    return "unanswered_comment" if notes["count"] == 1 else None


async def _feedback_reason(client: GitLabClient, mr: dict[str, Any]) -> str | None:
    """Return one matching reason, None for no match, or unchecked if the scan was incomplete."""
    total = mr["resolvableDiscussionsCount"]
    resolved = mr["resolvedDiscussionsCount"]
    if total is not None and resolved is not None:
        if total > resolved:
            return "open_thread"
        if total == resolved == mr["userDiscussionsCount"]:
            return None

    variables = {"fullPath": mr["project"]["fullPath"], "iid": mr["iid"], "after": None}
    for _ in range(MAX_PAGES):
        data = await client.graphql(FEEDBACK_DISCUSSIONS_QUERY, variables)
        # 🔒 Access can change between listing an MR and checking its comments.
        if not (node := (data["project"] or {}).get("mergeRequest")):
            return "unchecked"
        page = node["discussions"]
        for discussion in page["nodes"]:
            if reason := _discussion_reason(discussion):
                return reason
        if not page["pageInfo"]["hasNextPage"]:
            return None
        variables["after"] = page["pageInfo"]["endCursor"]
    return "unchecked"


@mcp.tool(name="unresolved-merge-requests", annotations={"readOnlyHint": True, "openWorldHint": True})
async def unresolved_merge_requests(ctx: Context, cursor: str | None = None) -> FeedbackInbox:
    """Find my open MRs across projects with an unresolved review thread or an unreplied plain comment.

    Like `glab mr list --author=@me`, with discussion checks. System notes do not count. Follow next_cursor
    even on empty pages. Check unchecked_urls with get_merge_request_threads if a discussion scan hit its
    page cap or the MR became inaccessible.
    """
    client = get_client(ctx)
    data = await client.graphql(AUTHORED_OPEN_QUERY, {"after": cursor})
    if not (user := data["currentUser"]):
        raise ToolError("Cannot identify the authenticated GitLab user. Check the token.")  # noqa: TRY003
    page = user["authoredMergeRequests"]
    rows = ["web_url\ttitle\treason"]
    unchecked = []
    for mr in page["nodes"]:
        reason = await _feedback_reason(client, mr)
        if reason == "unchecked":
            unchecked.append(mr["webUrl"])
        elif reason:
            rows.append(f"{mr['webUrl']}\t{_cell(mr['title'])}\t{reason}")
    return FeedbackInbox(
        merge_requests="\n".join(rows),
        next_cursor=page["pageInfo"]["endCursor"] if page["pageInfo"]["hasNextPage"] else None,
        unchecked_urls=unchecked,
    )


def _review_queue_cursor(tool: str, project: str, after: str) -> str:
    """Scope a GitLab continuation to this tool and project."""
    return encode_cursor({"tool": tool, "project": project, "after": after})


def _review_queue_after(tool: str, cursor: str, project: str) -> str:
    """Unwrap a cursor for this tool and project before contacting GitLab."""
    try:
        payload = decode_cursor(cursor, tool)
    except RecursionError:
        raise InvalidCursorError(tool) from None
    after = payload.get("after")
    if not isinstance(after, str) or not after.strip() or cursor != _review_queue_cursor(tool, project, after):
        raise InvalidCursorError(tool)
    return after


def _review_queue_user_id(user: object) -> int | None:
    """Return a valid GraphQL User ID, or None if GitLab did not identify the user."""
    if not isinstance(user, dict):
        return None
    try:
        return numeric_gid(user.get("id"), {"User"})
    except ToolError, ValueError:
        return None


def _review_queue_source(node: dict[str, Any]) -> SourceBranch | None:
    """Read valid source coordinates and require explicit source repository visibility."""
    project_id, branch = node.get("sourceProjectId"), node.get("sourceBranch")
    if type(project_id) is not int or project_id < 1 or not isinstance(branch, str) or not branch.strip():
        return None
    project_data = node.get("sourceProject")
    permissions = project_data.get("userPermissions") if isinstance(project_data, dict) else None
    can_download_code = isinstance(permissions, dict) and permissions.get("downloadCode") is True
    return SourceBranch(project_id, branch, can_download_code)


def _review_queue_candidate(node: object, queue: str) -> _ReviewCandidate:
    """Validate one GraphQL MR node without assuming that its author is visible."""
    invalid = f"GitLab returned an invalid merge request in the {queue}."
    if not isinstance(node, dict):
        raise ToolError(invalid)
    iid, title, web_url, draft = (node.get(key) for key in ("iid", "title", "webUrl", "draft"))
    # GraphQL returns IIDs as strings, but the REST endpoint uses the numeric IID.
    if (
        not isinstance(iid, str)
        or re.fullmatch(r"[1-9][0-9]*", iid) is None
        or not isinstance(title, str)
        or not isinstance(web_url, str)
        or not web_url.strip()
        or not isinstance(draft, bool)
    ):
        raise ToolError(invalid)
    try:
        rest_iid = int(iid)
    except ValueError:
        raise ToolError(invalid) from None
    author = node.get("author")
    username = author.get("username") if isinstance(author, dict) else None
    return _ReviewCandidate(
        iid=rest_iid,
        title=title,
        username=username if isinstance(username, str) and username.strip() else None,
        web_url=web_url,
        draft=draft,
        author_id=_review_queue_user_id(author),
        source=_review_queue_source(node),
    )


def _review_queue_next(page_info: object, after: str | None, queue: str) -> str | None:
    """Require a valid continuation that differs from the requested GraphQL cursor."""
    invalid = f"GitLab returned invalid project pagination for the {queue}."
    if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
        raise ToolError(invalid)
    end_cursor = page_info.get("endCursor")
    if end_cursor is not None and not isinstance(end_cursor, str):
        raise ToolError(invalid)
    if not page_info["hasNextPage"]:
        return None
    if not end_cursor or not end_cursor.strip() or end_cursor == after:
        raise ToolError(invalid)
    return end_cursor


def _review_queue_page(
    data: object, project: str, after: str | None, queue: str
) -> tuple[int, list[_ReviewCandidate], str | None]:
    """Validate the whole candidate page and caller before starting any REST note reads."""
    invalid = f"GitLab returned an invalid candidate page for the {queue}."
    if not isinstance(data, dict):
        raise ToolError(invalid)
    reviewer_id = _review_queue_user_id(data.get("currentUser"))
    if reviewer_id is None:
        raise ToolError("Cannot identify the authenticated GitLab user. Check the token.")  # noqa: TRY003
    project_data = data.get("project")
    if project_data is None:
        raise ProjectNotFoundError(project)
    connection = project_data.get("mergeRequests") if isinstance(project_data, dict) else None
    if not isinstance(connection, dict):
        raise ToolError(invalid)
    nodes = connection.get("nodes")
    if not isinstance(nodes, list) or len(nodes) > REVIEW_QUEUE_CANDIDATE_LIMIT:
        raise ToolError(invalid)
    next_after = _review_queue_next(connection.get("pageInfo"), after, queue)
    return reviewer_id, [_review_queue_candidate(node, queue) for node in nodes], next_after


async def _load_review_queue_page(
    ctx: Context, project: str, cursor: str | None, tool: str
) -> tuple[GitLabClient, int, list[_ReviewCandidate], str | None]:
    """Load one candidate page and its tool-specific continuation."""
    after = _review_queue_after(tool, cursor, project) if cursor is not None else None
    client = get_client(ctx)
    if tool == INITIAL_REVIEW_QUEUE_TOOL:
        queue, query = "initial review queue", INITIAL_REVIEW_QUEUE_QUERY
    else:
        queue, query = "re-review queue", RE_REVIEW_QUEUE_QUERY
    try:
        data = await client.graphql(query, {"fullPath": project, "first": REVIEW_QUEUE_CANDIDATE_LIMIT, "after": after})
    except AttributeError, KeyError, RecursionError, TypeError, ValueError:
        message = f"Could not read the {queue} from GitLab. Check the project and token."
        raise ToolError(message) from None
    reviewer_id, candidates, next_after = _review_queue_page(data, project, after, queue)
    next_cursor = _review_queue_cursor(tool, project, next_after) if next_after is not None else None
    return client, reviewer_id, candidates, next_cursor


def _initial_review_note_status(notes: object, reviewer_id: int) -> str | None:
    """Find a confirmed human note from the reviewer or flag malformed note data."""
    if not isinstance(notes, list) or len(notes) > INITIAL_REVIEW_NOTES_PER_PAGE:
        return "invalid_note_data"
    for note in notes:
        if not isinstance(note, dict) or not isinstance(note.get("system"), bool):
            return "invalid_note_data"
        if note["system"]:
            continue
        author = note.get("author")
        author_id = author.get("id") if isinstance(author, dict) else None
        if not is_int_at_least(author_id, 1):
            return "invalid_note_data"
        if author_id == reviewer_id:
            return "reviewed"
    return None


async def _initial_review_scan(client: GitLabClient, project: str, iid: int, reviewer_id: int) -> str | None:
    """Return reviewed, an unchecked reason, or None for a complete scan with no review."""
    path = f"{mr_rest_path(project, iid)}/notes"
    for page in range(1, MAX_PAGES + 1):
        try:
            notes, next_page = await client.get_bounded_json(
                path,
                require_next_page_header=True,
                max_bytes=INITIAL_REVIEW_NOTE_BYTE_LIMIT,
                page=page,
                per_page=INITIAL_REVIEW_NOTES_PER_PAGE,
                sort="asc",
                order_by="created_at",
            )
        except ToolError:
            return "notes_unavailable"
        if next_page is not None and next_page != page + 1:
            return "invalid_note_pagination"
        status = _initial_review_note_status(notes, reviewer_id)
        # Even an empty page can have more notes. Only the explicit last page ends a clean scan.
        if status is not None or next_page is None:
            return status
    return "note_page_limit"


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def list_initial_review_queue(
    ctx: Context,
    project: Project,
    cursor: Annotated[str | None, Field(description="Pass next_cursor from an earlier call for this project.")] = None,
) -> InitialReviewQueue:
    """List open project MRs that the token's user did not author or comment on, including drafts.

    Like `glab mr list` plus `glab api --paginate` on MR notes. A non-system note from this user counts as a
    comment, including a diff note or resolved reply. System notes (including approvals and assignments) do not.
    Results only reflect MRs and notes visible to the token and are not a snapshot across pages.

    Each call checks one page of up to 10 MRs, newest-created first, and reads at most 5 pages of 50
    notes per MR. `matches` is TSV with iid, title, author, web_url, and draft (true/false).
    `unchecked` is TSV with iid, web_url, and reason when an MR's author or notes could not be checked.
    Unchecked MRs are not matches, and note bodies are never returned.
    Pass `next_cursor` back for this project until it is null, even when a page has no matches.
    """
    client, reviewer_id, candidates, next_cursor = await _load_review_queue_page(
        ctx, project, cursor, INITIAL_REVIEW_QUEUE_TOOL
    )
    matches = ["iid\ttitle\tauthor\tweb_url\tdraft"]
    unchecked = ["iid\tweb_url\treason"]
    for mr in candidates:
        if mr.author_id == reviewer_id:
            continue
        status = (
            "author_unavailable"
            if mr.author_id is None or mr.username is None
            else await _initial_review_scan(client, project, mr.iid, reviewer_id)
        )
        if status is None:
            matches.append("\t".join(_cell(value) for value in (mr.iid, mr.title, mr.username, mr.web_url, mr.draft)))
        elif status != "reviewed":
            unchecked.append(f"{mr.iid}\t{_cell(mr.web_url)}\t{status}")
    return InitialReviewQueue(matches="\n".join(matches), unchecked="\n".join(unchecked), next_cursor=next_cursor)


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def list_re_review_queue(
    ctx: Context,
    project: Project,
    cursor: Annotated[str | None, Field(description="Pass next_cursor from an earlier call for this project.")] = None,
) -> ReReviewQueue:
    """Find open project MRs with an author push or reply after your latest review comment.

    Like `glab mr list` plus `glab api --paginate` on MR discussions and push event feeds.
    Checks up to 10 MRs per page, newest-created first, including drafts but not your own MRs.
    Any visible non-system note from you counts as a review comment, including resolved or standalone notes.
    A reply must be in a discussion you participated in. A push must be by the author to the exact source
    branch, including forks. Branch creation, edits to old comments, and MR update timestamps do not count.

    Discussion and event reads only reflect data visible to the token. Reads are limited to 5 pages of 50
    records for discussions and for each event feed, with a 2 MiB limit per page.
    Push checks require permission to download code from the source project.
    If the source project feed has more pages after the cap and shows no verified push, check the author's
    event feed. This adds at most 50 requests per call. The author feed can prove a push but cannot rule one out.
    GitLab keeps push events for about 3 years. `unchecked` reports incomplete checks without a proven match.
    `matches` fills in only proven activity; an empty cell does not rule out activity. No note bodies or raw events
    are returned.
    Follow `next_cursor` for this project until it is null, even on pages without matches.
    """
    client, reviewer_id, candidates, next_cursor = await _load_review_queue_page(
        ctx, project, cursor, RE_REVIEW_QUEUE_TOOL
    )
    matches = ["iid\ttitle\tauthor\tweb_url\tdraft\tauthor_push_at\tauthor_reply_at\tauthor_reply_url"]
    unchecked = ["iid\tweb_url\treason"]
    for mr in candidates:
        if mr.author_id == reviewer_id:
            continue
        if mr.author_id is None or mr.username is None:
            unchecked.append(f"{mr.iid}\t{_cell(mr.web_url)}\tauthor_unavailable")
            continue
        evidence = await check_re_review(client, ReviewTarget(project, mr.iid, mr.author_id, mr.source), reviewer_id)
        if evidence.unchecked_reason is not None:
            unchecked.append(f"{mr.iid}\t{_cell(mr.web_url)}\t{evidence.unchecked_reason}")
        elif evidence.push_at is not None or evidence.reply_at is not None:
            reply_url = f"{mr.web_url}#note_{evidence.reply_note_id}" if evidence.reply_note_id is not None else None
            values = (
                mr.iid,
                mr.title,
                mr.username,
                mr.web_url,
                mr.draft,
                evidence.push_at,
                evidence.reply_at,
                reply_url,
            )
            matches.append("\t".join(_cell(value) for value in values))
    return ReReviewQueue(matches="\n".join(matches), unchecked="\n".join(unchecked), next_cursor=next_cursor)


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def list_merge_requests(  # noqa: PLR0913, PLR0917 - each argument is a user-facing filter.
    ctx: Context,
    project: Project,
    state: MergeRequestState = "opened",
    author: Annotated[str | None, Field(description="Author username.")] = None,
    search: Annotated[
        str | None,
        Field(description="Search merge request titles or descriptions."),
    ] = None,
    approved: Annotated[
        bool | None,
        Field(description="True: only fully approved. False: only not fully approved."),
    ] = None,
    has_open_threads: Annotated[
        bool | None,
        Field(description="True: only MRs with unresolved threads. False: only MRs without."),
    ] = None,
    created_after: Annotated[
        str | None,
        Field(description="Timezone-aware ISO 8601 datetime. Date-only and timezone-naive values are not accepted."),
    ] = None,
    updated_after: Annotated[
        str | None,
        Field(description="Timezone-aware ISO 8601 datetime. Date-only and timezone-naive values are not accepted."),
    ] = None,
    target_branch: Annotated[str | None, Field(description="Only merge requests targeting this branch.")] = None,
    include_source_branch: Annotated[
        bool,
        Field(description="Append the source branch column. Defaults to false to keep output compact."),
    ] = False,
    include_target_branch: Annotated[
        bool,
        Field(description="Append the target branch column. Defaults to false to keep output compact."),
    ] = False,
    include_labels: Annotated[
        bool,
        Field(description="Append labels as a JSON array in one TSV cell. Defaults to false."),
    ] = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    include_created_at: Annotated[
        bool,
        Field(description="Append the creation date in YYYY-MM-DD format as the last TSV column. Defaults to false."),
    ] = False,
) -> MergeRequestList:
    """List merge requests in a project, newest-updated first.

    Equivalent to `glab mr list` with filters. The token needs the `read_api`
    scope. Results are TSV with a header row, and every row has every column.
    An empty cell means none, like no author or no approvers. Booleans are
    true or false. `updated` is a date. For a link, append an MR's `iid` to
    `web_url_prefix`.

    `approved` follows the instance rules: on Free it means at least one
    approval, on Premium and Ultimate it means all approval rules are met.
    `search` uses GitLab's `Project.mergeRequests(search:)` filter, which matches
    text in the title or description.
    `created_after` and `updated_after` accept timezone-aware ISO 8601 datetimes.
    `target_branch` filters by target branch. `include_source_branch`, `include_target_branch`, `include_labels`, and
    `include_created_at` append columns only when requested, in that order. `created_at` is a YYYY-MM-DD date and is
    always the last column when included. Labels are JSON arrays inside a TSV cell; `labels_complete` is false when
    any returned label list exceeds its first 100 labels.
    `approved` and `has_open_threads` are filtered after fetching, so the tool
    scans at most 5 pages. If `has_more` is true but fewer than `limit` MRs
    came back, the scan stopped early and more matches may exist.
    """
    created_after = _normalize_timestamp(created_after, "created_after")
    updated_after = _normalize_timestamp(updated_after, "updated_after")
    client = get_client(ctx)
    # Client-side filters can drop nodes, so fetch big pages to find matches faster.
    filtered = approved is not None or has_open_threads is not None
    variables: dict[str, Any] = {
        "fullPath": project,
        "state": state,
        "authorUsername": author,
        "search": search,
        "createdAfter": created_after,
        "updatedAfter": updated_after,
        "targetBranches": [target_branch] if target_branch is not None else None,
        "includeSourceBranch": include_source_branch,
        "includeTargetBranch": include_target_branch,
        "includeLabels": include_labels,
        "includeCreatedAt": include_created_at,
        "after": None,
        "first": 100 if filtered else limit,
    }

    collected: list[MergeRequestSummary] = []
    has_next = False
    for _ in range(MAX_PAGES):
        data = await client.graphql(MERGE_REQUESTS_QUERY, variables)
        if data["project"] is None:
            raise ProjectNotFoundError(project)
        connection = data["project"]["mergeRequests"]
        summaries = [
            _to_summary(
                node,
                include_source_branch=include_source_branch,
                include_target_branch=include_target_branch,
                include_labels=include_labels,
                include_created_at=include_created_at,
            )
            for node in connection["nodes"]
        ]
        collected.extend(mr for mr in summaries if _matches(mr, approved, has_open_threads))
        page_info = connection["pageInfo"]
        has_next = page_info["hasNextPage"]
        if len(collected) >= limit or not has_next:
            break
        variables["after"] = page_info["endCursor"]

    displayed = collected[:limit]
    return MergeRequestList(
        web_url_prefix=f"{client.settings.url}/{project}/-/merge_requests/",
        merge_requests=_to_tsv(
            displayed,
            include_source_branch=include_source_branch,
            include_target_branch=include_target_branch,
            include_labels=include_labels,
            include_created_at=include_created_at,
        ),
        has_more=len(collected) > limit or has_next,
        labels_complete=not any(mr.labels_truncated for mr in displayed) if include_labels else None,
    )


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def list_merge_train(
    ctx: Context,
    project: Project,
    target_branch: Annotated[
        str | None,
        Field(description="Only this target branch. Omit for all active trains."),
    ] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> MergeTrainList:
    """List active merge train entries, like `glab api projects/:id/merge_trains?scope=active&sort=asc`.

    Requires the `read_api` scope and GitLab Premium or Ultimate. Active trains include cars that are waiting,
    not only cars currently running. TSV columns are `target_branch`, `position`, `iid`, `title`, `author`, `status`,
    `pipeline_id`, and `pipeline_status`; positions are one-based within each target branch, not a global queue.
    Empty cells mean unknown or none. The scan reads at most 5 pages; `has_more` means entries or trains remain,
    or the page cap stopped the scan. Set `target_branch` to narrow the scan, or increase `limit` for more entries.
    """
    client = get_client(ctx)
    entries: list[str] = []
    outer_after: str | None = None
    car_after: str | None = None
    position = 1
    has_more = False

    for _ in range(MAX_PAGES):
        variables = {
            "fullPath": project,
            "targetBranches": [target_branch] if target_branch is not None else None,
            "after": outer_after,
            "carAfter": car_after,
            "first": limit - len(entries),
        }
        data = await client.graphql(MERGE_TRAIN_QUERY, variables)
        if data["project"] is None:
            raise ProjectNotFoundError(project)
        trains = data["project"]["mergeTrains"]
        train_nodes = trains["nodes"]
        if not train_nodes:
            # The connection can drain between pages. An empty page is complete even if pageInfo is stale.
            has_more = False
            break

        train = train_nodes[0]
        cars = train["cars"]
        car_nodes = cars["nodes"]
        entries.extend(
            _to_merge_train_entry(train["targetBranch"], car_position, car)
            for car_position, car in enumerate(car_nodes, start=position)
        )
        position += len(car_nodes)

        cars_page_info = cars["pageInfo"]
        trains_page_info = trains["pageInfo"]
        has_more = cars_page_info["hasNextPage"] or trains_page_info["hasNextPage"]
        if len(entries) >= limit or not has_more:
            break
        if cars_page_info["hasNextPage"]:
            car_after = cars_page_info["endCursor"]
        else:
            outer_after = trains_page_info["endCursor"]
            car_after = None
            position = 1

    header = "target_branch\tposition\tiid\ttitle\tauthor\tstatus\tpipeline_id\tpipeline_status"
    return MergeTrainList(
        web_url_prefix=f"{client.settings.url}/{project}/-/merge_requests/",
        entries="\n".join([header, *entries]),
        has_more=has_more,
    )


def _cap_description(description: str | None, limit: int = DESCRIPTION_CAP) -> tuple[str, bool]:
    """Cut a description to the requested number of characters.

    Returns the text and whether it was cut. Empty text stays empty, so it is left out.
    """
    if not description or limit == 0:
        return "", False
    return description[:limit], len(description) > limit


def _description_hash(description: str | None) -> str:
    """Hash the full raw description as UTF-8, treating null as empty text."""
    return hashlib.sha256((description or "").encode("utf-8")).hexdigest()


def _validate_focus(  # noqa: PLR0913 - focused reads share these independent options.
    section: str | list[str] | None,
    headings_only: bool,
    include_description: bool,
    description_limit: int,
    description_offset: int,
    *,
    find: list[str] | None,
    find_context: int,
) -> bool:
    """Check the shared focused-read options, then reject them on a continuation page."""
    focused = validate_focus_options(
        section, headings_only, include_description, description_limit, find=find, find_context=find_context
    )
    if focused and description_offset > 0:
        if find is not None:
            raise ToolError("find reads the whole description, so description_offset must be 0.")  # noqa: TRY003
        raise ToolError("section and headings_only read the whole description, so description_offset must be 0.")  # noqa: TRY003
    return focused


def _focus_description(
    detail: MergeRequestDetail,
    description: str,
    section: str | list[str] | None,
    headings_only: bool,
    description_limit: int,
) -> None:
    """Replace the first description page with only the requested headings or sections."""
    text, truncated, headings, sections = focused_description(description, section, headings_only, description_limit)
    detail.description = text or ""
    detail.description_truncated = truncated
    detail.next_description_offset = None  # 📑 Focused reads are complete, so there is no page to continue.
    detail.headings = headings
    detail.sections = sections


def _validate_description_options(
    include_description: bool, description_limit: int, description_offset: int, include_description_hash: bool
) -> None:
    """Reject paging or hashing when the description will not be fetched."""
    if description_offset > 0 and (not include_description or description_limit == 0):
        raise ToolError(  # noqa: TRY003 - name both incompatible options for an actionable error.
            "description_offset must be 0 unless include_description is true and description_limit is greater than 0."
        )
    if include_description_hash and (not include_description or description_limit == 0):
        raise ToolError(  # noqa: TRY003 - name the incompatible options for an actionable error.
            "include_description_hash requires include_description to be true and description_limit to be "
            "greater than 0."
        )


def _extract_issue_keys(
    title: str,
    description: str | None,
    prefixes: list[str] | None,
    custom_pattern: Any | None = None,
) -> tuple[list[str], bool]:
    """Return unique keys in first-seen order using default parsing or a supplied custom pattern."""
    if custom_pattern is not None:
        return _extract_custom_issue_keys(title, description, custom_pattern)

    text = f"{title}\n{description or ''}"
    keys: list[str] = []
    seen: set[str] = set()
    for match in ISSUE_KEY_PATTERN.finditer(text):
        key = match[1]
        # Skip the first half of an advisory ID only for default extraction. Explicit prefixes keep every match.
        if prefixes is None and ID_CONTINUATION_PATTERN.match(text, match.end()):
            continue
        if prefixes is not None and not any(key.startswith(f"{prefix}-") for prefix in prefixes):
            continue
        if key in seen:
            continue
        seen.add(key)
        if len(keys) == ISSUE_KEY_CAP:
            return keys, True
        keys.append(key)
    return keys, False


def _extract_custom_issue_keys(
    title: str,
    description: str | None,
    pattern: Any,
) -> tuple[list[str], bool]:
    """Return bounded full-match keys from caller-authored regex over the requested source text."""
    text = f"{title}\n{description or ''}"
    truncated = len(text) > ISSUE_KEY_SCAN_CAP
    text = text[:ISSUE_KEY_SCAN_CAP]
    keys: list[str] = []
    seen: set[str] = set()
    try:
        for match in pattern.finditer(text, timeout=ISSUE_KEY_MATCH_TIMEOUT):
            key = match.group(0)
            if not key:
                continue
            if len(key) > ISSUE_KEY_MAX_LENGTH:
                truncated = True
                continue
            if key in seen:
                continue
            if len(keys) == ISSUE_KEY_CAP:
                truncated = True
                break
            seen.add(key)
            keys.append(key)
    except TimeoutError:
        raise ToolError(  # noqa: TRY003
            "Matching issue_key_pattern exceeded its 50 ms timeout. Simplify issue_key_pattern and try again."
        ) from None
    return keys, truncated


def _compile_issue_key_pattern(
    issue_key_pattern: str | None,
    issue_key_prefixes: list[str] | None,
) -> Any | None:
    """Validate issue-key filters and compile a custom pattern before any GitLab request."""
    if issue_key_pattern is not None and issue_key_prefixes is not None:
        raise ToolError("issue_key_pattern cannot be used with issue_key_prefixes.")  # noqa: TRY003
    if issue_key_prefixes is not None and any(
        not ISSUE_KEY_PREFIX_PATTERN.fullmatch(prefix) for prefix in issue_key_prefixes
    ):
        message = (
            "Each issue_key_prefixes item must start with an uppercase ASCII letter and contain only "
            "uppercase letters, digits, or underscores, up to 32 characters."
        )
        raise ToolError(message)
    if issue_key_pattern is None:
        return None
    try:
        return regex.compile(issue_key_pattern)
    except regex.error:
        raise ToolError("issue_key_pattern must be a valid regular expression.") from None  # noqa: TRY003


def _to_reviewer(node: dict[str, Any]) -> Reviewer:
    """Convert one reviewer node. A null interaction means GitLab has no review state for them."""
    interaction = node["mergeRequestInteraction"]
    review_state = interaction["reviewState"] if interaction else None
    return Reviewer(username=node["username"], review_state=lower_or_empty(review_state))


def _to_diff_summary(stats: dict[str, Any] | None) -> DiffSummary | None:
    """Convert the diff stats. The stats can be null, so check before reading them."""
    if stats is None:
        return None
    return DiffSummary(files=stats["fileCount"], additions=stats["additions"], deletions=stats["deletions"])


def _is_open_thread(discussion: dict[str, Any]) -> bool:
    """Return True for an unresolved, resolvable thread that starts with a human note.

    System notes, like "changed the title", are skipped because agents act on
    human feedback.
    """
    first = discussion["notes"]["nodes"][0]
    return discussion["resolvable"] and not discussion["resolved"] and not first["system"]


def _to_thread_ref(discussion: dict[str, Any]) -> ThreadRef:
    """Convert one open discussion into a thread ref, using its first note for the details."""
    notes = discussion["notes"]
    first = notes["nodes"][0]
    author = first["author"]  # A deleted or banned author comes back as null.
    return ThreadRef(
        id=bare_id(discussion["id"]),
        by=author_display(author),
        notes=notes["count"],
        **position_fields(first["position"]),
    )


def _to_thread_counts(node: dict[str, Any]) -> tuple[int, int]:
    """Return the open and resolved counts, treating null GraphQL counts as zero."""
    resolvable = node["resolvableDiscussionsCount"] or 0
    resolved = node["resolvedDiscussionsCount"] or 0
    return resolvable - resolved, resolved


def _pipeline_stages(pipeline: dict[str, Any] | None) -> tuple[str, bool]:
    """Render up to 100 stages and report missing or truncated data."""
    lines = ["name\tstatus"]
    if pipeline is None:
        return lines[0], True
    connection = pipeline.get("stages")
    if connection is None:
        return lines[0], False
    nodes = connection.get("nodes")
    page_info = connection.get("pageInfo") or {}
    if nodes is None:
        return lines[0], False
    complete = page_info.get("hasNextPage") is False and len(nodes) <= PIPELINE_STAGES_CAP
    for stage_node in nodes[:PIPELINE_STAGES_CAP]:
        # A null node or cell is unknown, even though its TSV cell is empty.
        stage = stage_node or {}
        name = stage.get("name")
        status = stage.get("status")
        if name is None or status is None:
            complete = False
        lines.append(f"{_cell(name)}\t{_cell(lower_or_empty(status))}")
    return "\n".join(lines), complete


def _to_status(node: dict[str, Any], *, include_pipeline_stages: bool = False) -> MergeRequestStatus:
    """Convert the minimal GraphQL response into required status facts."""
    pipeline = node["headPipeline"]
    stages, stages_complete = _pipeline_stages(pipeline) if include_pipeline_stages else (None, None)
    return MergeRequestStatus(
        iid=int(node["iid"]),
        title=node["title"],
        state=lower_or_empty(node["state"]),
        source_branch=node["sourceBranch"],
        head_sha=diff_refs_head_sha(node["diffRefs"]),
        pipeline_status=lower_or_empty(pipeline["status"]) if pipeline else "",
        latest_pipeline_id=(
            numeric_gid(pipeline.get("id"), {"Ci::Pipeline"}) if pipeline and pipeline.get("id") is not None else None
        ),
        pipeline_sha=(pipeline.get("sha") or "") if pipeline else "",
        merge_status=lower_or_empty(node["detailedMergeStatus"]),
        approved=node["approved"],
        open_thread_count=_to_thread_counts(node)[0],
        pipeline_stages=stages,
        pipeline_stages_complete=stages_complete,
    )


def _comment_thread_count(node: dict[str, Any]) -> int:
    """Return the count of human discussions that cannot be resolved, like a plain `LGTM` comment.

    GitLab counts every discussion with a human note in `userDiscussionsCount`, and only resolvable ones in
    `resolvableDiscussionsCount`, so the difference is the comment-only threads. Null counts mean zero.
    """
    return max((node.get("userDiscussionsCount") or 0) - (node["resolvableDiscussionsCount"] or 0), 0)


def _to_thread_index(node: dict[str, Any]) -> ThreadIndex:
    """Build the thread index from the exact counts and the first page of discussions.

    Only one page of discussions is read, so `index_complete` is false when
    GitLab has another page.
    """
    # Only the list below can be partial, never the counts.
    open_count, resolved_count = _to_thread_counts(node)
    discussions = node["discussions"]
    open_discussions = [discussion for discussion in discussions["nodes"] if _is_open_thread(discussion)]
    return ThreadIndex(
        open_count=open_count,
        resolved_count=resolved_count,
        open=[_to_thread_ref(discussion) for discussion in open_discussions[:THREAD_INDEX_CAP]],
        index_complete=len(open_discussions) <= THREAD_INDEX_CAP and not discussions["pageInfo"]["hasNextPage"],
    )


def _merged_metadata(node: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return date-only merge metadata for merged requests with available values."""
    if node["state"] != "merged":
        return None, None
    merged_at = node.get("mergedAt")
    merge_user = node.get("mergeUser")
    return merged_at[:10] if merged_at else None, merge_user.get("username") if merge_user else None


def _to_detail(  # noqa: PLR0913 - each detail option controls a distinct optional output field.
    node: dict[str, Any],
    *,
    include_description: bool,
    include_labels: bool,
    include_threads: bool,
    issue_key_prefixes: list[str] | None,
    description_limit: int,
    description_offset: int,
    custom_issue_key_pattern: Any | None = None,
) -> MergeRequestDetail:
    """Convert one GraphQL merge request node into the detail shape.

    When the description was skipped or is absent from the query result, it and its flag are left out.
    """
    # A deleted or banned author comes back as null.
    author = node["author"]
    # headPipeline can be null, so check before reading it.
    pipeline = node["headPipeline"]
    pipeline_id = (
        numeric_gid(pipeline.get("id"), {"Ci::Pipeline"}) if pipeline and pipeline.get("id") is not None else None
    )
    pipeline_status = lower_or_empty(pipeline["status"]) if pipeline else ""
    merge_status = lower_or_empty(node["detailedMergeStatus"])
    created_at = node.get("createdAt")
    merged_at, merged_by = _merged_metadata(node)
    description, description_truncated, next_description_offset = page_text(
        (node.get("description") or "") if include_description else "",
        description_limit,
        description_offset,
    )
    label_connection = node.get("labels") if include_labels else None
    issue_keys, issue_keys_truncated = _extract_issue_keys(
        node["title"],
        node.get("description"),
        issue_key_prefixes,
        custom_issue_key_pattern,
    )
    open_thread_count, resolved_thread_count = _to_thread_counts(node) if not include_threads else (None, None)
    comment_thread_count = _comment_thread_count(node) if not include_threads else 0
    return MergeRequestDetail(
        iid=int(node["iid"]),  # GraphQL sends IIDs as strings.
        title=node["title"],
        state=node["state"],
        created_at=created_at[:10] if created_at else None,
        merged_at=merged_at,
        merged_by=merged_by,
        draft=node["draft"],
        author=author["username"] if author else "",
        author_id=numeric_gid(author["id"], {"User"}) if author else None,
        labels=[label["title"] for label in label_connection["nodes"]] if label_connection else None,
        labels_truncated=label_connection["pageInfo"]["hasNextPage"] if label_connection else None,
        source_branch=node["sourceBranch"],
        target_branch=node["targetBranch"],
        head_sha=diff_refs_head_sha(node["diffRefs"]),
        description=description,
        description_truncated=description_truncated,
        next_description_offset=next_description_offset,
        issue_keys=issue_keys or None,
        issue_keys_truncated=issue_keys_truncated or None,
        merge_status=merge_status,
        should_be_rebased=node["shouldBeRebased"],
        conflicts=node["conflicts"],
        approved=node["approved"],
        approved_by=[user["username"] for user in node["approvedBy"]["nodes"]],
        reviewers=[_to_reviewer(reviewer) for reviewer in node["reviewers"]["nodes"]],
        pipeline_status=pipeline_status,
        needs_mr_pipeline=needs_mr_pipeline(node["state"], merge_status, pipeline_status),
        pipeline_sha=(pipeline.get("sha") or "") if pipeline else "",
        # Branch pipelines send a null event type. 🚦
        pipeline_event_type=lower_or_empty(pipeline.get("mergeRequestEventType")) if pipeline else "",
        latest_pipeline_id=pipeline_id,
        auto_merge_strategy=node["autoMergeStrategy"] or "",
        changes=_to_diff_summary(node["diffStatsSummary"]),
        open_thread_count=open_thread_count,
        resolved_thread_count=resolved_thread_count,
        comment_thread_count=comment_thread_count,
        threads=_to_thread_index(node) if include_threads else None,
    )


def _to_compact_detail(
    node: dict[str, Any],
    *,
    include_description: bool,
    description_limit: int,
) -> CompactMergeRequest:
    """Convert one compact GraphQL merge request node to its output model."""
    # A deleted or banned author comes back as null.
    author = node["author"]
    # headPipeline can be null, so check before reading it.
    pipeline = node["headPipeline"]
    pipeline_status = lower_or_empty(pipeline["status"]) if pipeline else ""
    merge_status = lower_or_empty(node["detailedMergeStatus"])
    merged_at, merged_by = _merged_metadata(node)
    description, description_truncated = _cap_description(
        node.get("description") if include_description else None,
        description_limit,
    )
    return CompactMergeRequest(
        iid=int(node["iid"]),  # GraphQL sends IIDs as strings.
        title=node["title"],
        state=node["state"],
        merged_at=merged_at,
        merged_by=merged_by,
        # Only requested with include_activity, so the key is absent otherwise.
        updated_at=_utc_second(node["updatedAt"]) if node.get("updatedAt") else None,
        draft=node["draft"],
        author=author["username"] if author else "",
        source_branch=node["sourceBranch"],
        target_branch=node["targetBranch"],
        head_sha=diff_refs_head_sha(node["diffRefs"]),
        merge_status=merge_status,
        should_be_rebased=node["shouldBeRebased"],
        conflicts=node["conflicts"],
        approved=node["approved"],
        approved_by=[user["username"] for user in node["approvedBy"]["nodes"]],
        pipeline_status=pipeline_status,
        needs_mr_pipeline=needs_mr_pipeline(node["state"], merge_status, pipeline_status),
        description=description,
        description_truncated=description_truncated,
    )


async def _add_blockers(
    client: GitLabClient,
    project: str,
    details: list[MergeRequestDetail] | list[CompactMergeRequest],
) -> None:
    """Fill the blocker fields of every blocked merge request, using one lookup for all of them.

    The lookup is extra detail, so a failure leaves the fields empty and the read still succeeds.
    """
    blocked = [detail for detail in details if detail.merge_status == BLOCKED_STATUS]
    if not blocked:
        return
    try:
        blockers = await fetch_blockers(client, project, [detail.iid for detail in blocked])
    except ToolError:
        # Some GitLab editions lack this field, and a token may not be allowed to read it. The MR status still stands.
        return
    for detail in blocked:
        found = blockers[detail.iid]
        detail.blocked_by = found.iids
        detail.hidden_blockers = found.hidden


async def _add_commits_behind(
    client: GitLabClient,
    project: str,
    details: list[MergeRequestDetail] | list[CompactMergeRequest],
) -> None:
    """Fill `commits_behind` for each open merge request, with one REST call per merge request.

    Merged and closed merge requests are skipped, because their source branch no longer moves and the count
    means little. The count is extra detail, like blockers, so a failed read leaves the field empty and the
    merge request read still succeeds. A refused read, such as a token limit, must not hide the rest of the MR.
    """
    for detail in details:
        if detail.state != "opened":
            continue
        try:
            mr = await client.get(mr_rest_path(project, detail.iid), include_diverged_commits_count=True)
        except ToolError:
            continue
        detail.commits_behind = mr.get("diverged_commits_count")  # GitLab may send null.


def _utc_second(value: str) -> str:
    """Return an ISO time in UTC to the second, like `2026-10-21T09:00:00Z`.

    GitLab always sends an offset, so the parsed time is timezone-aware and `astimezone` is safe. Milliseconds
    are dropped to keep the output short. Two events in the same second then tie, and the first in list order wins.
    """
    return datetime.fromisoformat(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _username(user: dict[str, Any] | None) -> str:
    """Return a user's username, or an empty string when GitLab sends null for a deleted or banned user."""
    return user["username"] if user else ""


def _one_line(text: str) -> str:
    """Collapse runs of whitespace into single spaces, then cut the text to the summary cap.

    The ellipsis counts toward the cap, so a cut summary is exactly `ACTIVITY_SUMMARY_CAP` characters long.
    """
    line = " ".join(text.split())
    return f"{line[: ACTIVITY_SUMMARY_CAP - 1]}…" if len(line) > ACTIVITY_SUMMARY_CAP else line


def _note_activity(note: dict[str, Any]) -> Activity:
    """Describe a note as a system note or a comment.

    Comments show their length, not their text, to keep the output small. Notes are dated by creation, so an old
    thread that was resolved or edited does not look like new activity.
    """
    at = _utc_second(note["created_at"])
    author = _username(note["author"])
    body = note["body"] or ""
    if note["system"]:
        return Activity(at=at, by=author, kind="system", summary=_one_line(body))
    return Activity(at=at, by=author, kind="comment", summary=f"comment ({len(body)} chars)")


def _event_summary(kind: EventKind, event: dict[str, Any]) -> str:
    """Return a short summary such as "added label tech-debt" or "merged".

    A state event names the new state. Label and milestone events name their target, which GitLab sends as null
    after the target is deleted, so the summary then keeps only the verb and the kind.
    """
    if kind == "state":
        return event["state"]
    verb = ACTIVITY_VERBS.get(event["action"], "changed")
    target = event[kind]
    if target is None:
        return f"{verb} {kind}"
    name = target["name"] if kind == "label" else target["title"]
    return f"{verb} {kind} {name}"


def _event_activity(kind: EventKind, event: dict[str, Any]) -> Activity:
    """Describe the newest label, state, or milestone event as an activity."""
    return Activity(
        at=_utc_second(event["created_at"]),
        by=_username(event["user"]),
        kind=kind,
        summary=_event_summary(kind, event),
    )


def _activity_time(activity: Activity) -> datetime:
    """Parse an activity time so that candidates compare by instant, not by text."""
    return datetime.fromisoformat(activity.at)


async def _newest_event(client: GitLabClient, path: str) -> tuple[dict[str, Any] | None, bool]:
    """Return the newest event of one resource event list, and whether the scan stopped before the last page.

    GitLab lists these events oldest first, so the newest event is the last item of the last page. The scan is
    capped at MAX_PAGES pages. A longer list returns the last event read and reports that it was cut short.
    """
    newest: dict[str, Any] | None = None
    page = 1
    for _ in range(MAX_PAGES):
        events, next_page = await client.get_page(path, per_page=100, page=page)
        if events:
            newest = events[-1]  # Later pages overwrite earlier ones, so the final value is the newest event.
        if next_page is None:
            return newest, False
        page = next_page
    return newest, True


async def _add_activity(
    client: GitLabClient,
    project: str,
    merge_requests: list[CompactMergeRequest],
) -> None:
    """Fill last_pushed_at, last_activity, and activity_incomplete with five REST reads per merge request, in sequence.

    Merged and closed merge requests are included, because their history still matters. Each read is independent:
    a failed read only marks the merge request as incomplete, and the other reads still count. 🔍
    """
    for merge_request in merge_requests:
        mr = mr_rest_path(project, merge_request.iid)
        candidates: list[Activity] = []
        incomplete = False
        try:
            versions = await client.get(f"{mr}/versions", per_page=1)  # GitLab lists the newest version first.
        except ToolError:
            incomplete = True
        else:
            merge_request.last_pushed_at = _utc_second(versions[0]["created_at"]) if versions else None
        try:
            # GitLab drops notes the token cannot read after paging, so one note per page can come back empty.
            # Read 20 and keep only the first, which is the newest.
            notes = await client.get(f"{mr}/notes", sort="desc", order_by="created_at", per_page=20)
        except ToolError:
            incomplete = True
        else:
            candidates.extend(_note_activity(note) for note in notes[:1])
        for path, kind in ACTIVITY_EVENT_READS:
            try:
                event, cut_short = await _newest_event(client, f"{mr}/{path}")
            except ToolError:
                incomplete = True
                continue
            incomplete |= cut_short
            if event is not None:
                candidates.append(_event_activity(kind, event))
        merge_request.last_activity = max(candidates, key=_activity_time, default=None)
        merge_request.activity_incomplete = incomplete


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    output_schema=GET_MERGE_REQUEST_OUTPUT_SCHEMA,
)
async def get_merge_request(  # noqa: C901, PLR0912, PLR0913, PLR0917 - optional details need branches and arguments.
    ctx: Context,
    project: Project,
    iid: Iid,
    include_jobs: Annotated[
        bool,
        Field(
            description=(
                "Include failed job IDs and names as TSV. Defaults to false to keep output compact; "
                "ignored on continuation pages."
            ),
        ),
    ] = False,
    include_description: Annotated[
        bool,
        Field(
            description="True includes the description. Defaults to false to save tokens; issue_keys scan it anyway."
        ),
    ] = False,
    include_labels: Annotated[
        bool,
        Field(
            description="Include the first 100 labels. Defaults to false; ignored on continuation pages.",
        ),
    ] = False,
    include_threads: Annotated[
        bool,
        Field(
            description=(
                "Include the first page of open thread refs. Defaults to true; false skips discussion data but returns "
                "open_thread_count, resolved_thread_count, and comment_thread_count. Ignored on continuation pages."
            ),
        ),
    ] = True,
    issue_key_prefixes: Annotated[
        list[str] | None,
        Field(
            max_length=20,
            description=(
                "Optional literal prefixes for first-page issue keys. Each prefix must start with an uppercase ASCII "
                "letter, followed by up to 31 uppercase letters, digits, or underscores."
            ),
        ),
    ] = None,
    issue_key_pattern: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=256,
            description=(
                "Optional caller-authored regex that replaces first-page issue-key extraction. Matches return the full "
                "text, preserve case, and are limited to 256 characters. The scan is limited to 65,536 characters "
                "with a 50 ms matching timeout. Timeout does not sandbox pattern compilation. Cannot be combined "
                "with issue_key_prefixes."
            ),
        ),
    ] = None,
    description_limit: Annotated[
        int,
        Field(
            ge=0,
            le=DESCRIPTION_PAGE_MAX,
            description=(
                "Maximum description page length in characters, from 0 to 12000; defaults to 4000. Raise it to "
                "read a long description in one call. The limit is soft: a final tail up to a quarter of it is "
                "included to save a call."
            ),
        ),
    ] = DESCRIPTION_CAP,
    description_offset: Annotated[
        int,
        Field(
            ge=0,
            description=(
                "Character offset for the description page. Nonzero offsets return description-only pages; "
                "use next_description_offset to continue."
            ),
        ),
    ] = 0,
    include_commits_behind: Annotated[
        bool,
        Field(
            description=(
                "Add commits_behind, the number of target branch commits missing from the source branch. "
                "One extra REST call per MR. Defaults to false; ignored on continuation pages."
            ),
        ),
    ] = False,
    include_description_hash: Annotated[
        bool,
        Field(
            description=(
                "Include the full description SHA-256 hash on the first page. Continuation pages always include it; "
                "compare hashes and restart paging if they differ. Requires include_description=true and a positive "
                "description_limit."
            ),
        ),
    ] = False,
    section: Annotated[
        str | list[str] | None,
        Field(
            description=(
                "One heading or a list of headings to read instead of the whole description: exact text, or a unique "
                "leading word or ID such as AC-2. A string returns "
                "description and, when cut, description_truncated. A list returns sections with heading, content, "
                "and, when cut, truncated. Requires include_description=true and description_offset=0."
            ),
        ),
    ] = None,
    headings_only: Annotated[
        bool,
        Field(
            description=(
                "Return only the description's ATX heading names in headings. Requires include_description=true "
                "and description_offset=0."
            ),
        ),
    ] = False,
    find: Annotated[
        list[str] | None,
        Field(max_length=20, description="Find 1 to 20 case-sensitive literal terms in description lines."),
    ] = None,
    find_context: Annotated[
        int,
        Field(ge=0, le=3, description="Extra lines before and after each find hit; requires find when nonzero."),
    ] = 0,
    include_commits: Annotated[
        bool,
        Field(description="Include subjects of the newest 50 commits, oldest first. Ignored on continuation pages."),
    ] = False,
    view: Annotated[
        Literal["full", "status"],
        Field(
            description="Status includes MR identity and compact recheck facts; ignores detail and description options."
        ),
    ] = "full",
    include_pipeline_stages: Annotated[
        bool,
        Field(description="Include up to 100 head pipeline stages in status view; ignored outside status view."),
    ] = False,
) -> MergeRequestDetail | MergeRequestDescriptionPage | MergeRequestStatus:
    """Review merge request status, reviewers, approvals, and CI. Like `glab mr view`.

    `merge_status` determines mergeability; threads and CI do not always block merging. `approved` means one approval
    on Free, all rules passed on Premium/Ultimate. `auto_merge_strategy` identifies checks or train waits.
    Missing fields mean false or empty. `created_at` is YYYY-MM-DD.

    `threads.open` IDs go to get_merge_request_threads; `index_complete=false` means a partial index.
    `include_threads=false` skips the index but keeps open, resolved, and comment-only counts. Skip reads if all are
    zero; batch reads for several MRs. `line` is a new-file line; `old_line` is a deleted line.

    `view=status` ignores detail and description options. `include_pipeline_stages` adds name/status TSV;
    `pipeline_stages_complete=false` means missing or partial data, not CI success.
    After a push, confirm `head_sha` matches the pushed SHA before checking `pipeline_sha` and `pipeline_status`.
    A different pipeline SHA is expected for `pipeline_event_type=merged_result` or `merge_train`, which test merge
    commits; absent or `detached` event types in the full view mean stale CI. Status omits the event type, so use the
    full view to classify a different pipeline SHA. Missing SHA means unknown, not passed.
    `latest_pipeline_id` identifies the head pipeline. `include_jobs` adds failed-job TSV; `jobs_complete=false`
    means the scan hit its cap. No head pipeline means no job fetch.

    Descriptions are opt-in. With `include_description=true`, follow `next_description_offset` or set
    `description_limit` up to 12000. Nonzero offsets return description-only pages and ignore detail flags. Pages allow
    a final tail up to 25% above the limit. Set `include_description_hash=true` on page one; compare the raw UTF-8
    SHA-256 `description_hash` (null treated as empty) on later pages; restart if changed.
    `headings_only` lists ATX headings outside fences. `section` matches exact headings case-insensitively or unique
    leading words/IDs; a string returns description, a list returns sections. Unknown headings list options.
    Focused reads require a positive limit, reject offsets, and share a content cap.
    `find` returns matching lines with 1-based line numbers, code-point `description_offset` values, and JSON text to
    decode and copy into edit `old_text`; `find_missing` and `find_truncated` report omissions.
    It includes `description_hash` for `edit_merge_request_description(expected_hash=...)`.

    `issue_keys` has up to 100 unique title/raw-description keys. Default extraction skips partial advisory IDs
    such as CVE-2024-1 or RHSA-2026:1234. `issue_key_prefixes` keep partials; `issue_key_pattern` replaces extraction,
    preserves full matches/case, and cannot be combined with prefixes. `issue_keys_truncated` flags limits.
    `include_labels` adds up to 100 labels; `labels_truncated` flags omissions. `blocked_by` lists blocking IIDs;
    `hidden_blockers` flags hidden blockers. `commits_behind` is open-MR only; omitted if unavailable.
    `include_commits` returns the newest 50 commits oldest-first as nine-character SHAs and subjects;
    `commits_truncated` flags older omissions. Use `api_get(resource='mr_commits')` for full messages and trailers.
    """
    if view == "status":
        node = await fetch_merge_request(
            get_client(ctx), MERGE_REQUEST_STATUS_QUERY, project, iid, includePipelineStages=include_pipeline_stages
        )
        return _to_status(node, include_pipeline_stages=include_pipeline_stages)
    _validate_description_options(include_description, description_limit, description_offset, include_description_hash)
    focused = _validate_focus(
        section,
        headings_only,
        include_description,
        description_limit,
        description_offset,
        find=find,
        find_context=find_context,
    )
    include_description = include_description and description_limit > 0
    custom_issue_key_pattern = _compile_issue_key_pattern(issue_key_pattern, issue_key_prefixes)
    client = get_client(ctx)
    if description_offset > 0:
        node = await fetch_merge_request(client, MERGE_REQUEST_DESCRIPTION_QUERY, project, iid)
        raw_description = node.get("description")
        description, description_truncated, next_description_offset = page_text(
            raw_description or "", description_limit, description_offset
        )
        return MergeRequestDescriptionPage(
            iid=iid,
            description=description,
            description_truncated=description_truncated,
            next_description_offset=next_description_offset,
            description_hash=_description_hash(raw_description),
        )
    node = await fetch_merge_request(
        client,
        MERGE_REQUEST_QUERY,
        project,
        iid,
        includeLabels=include_labels,
        includeThreads=include_threads,
        includeCommits=include_commits,
    )
    detail = _to_detail(
        node,
        include_description=include_description,
        include_labels=include_labels,
        include_threads=include_threads,
        issue_key_prefixes=issue_key_prefixes,
        description_limit=description_limit,
        description_offset=description_offset,
        custom_issue_key_pattern=custom_issue_key_pattern,
    )
    if include_commits:
        connection = node["commits"]
        commits = connection["nodes"]
        # GitLab returns the newest commits first; reverse only the selected page, not the full history.
        detail.commits = [f"{commit['sha'][:9]} {commit['title']}" for commit in reversed(commits[:50])]
        detail.commits_truncated = connection["pageInfo"]["hasNextPage"] or len(commits) > 50  # noqa: PLR2004
    if find is not None:
        detail.find_matches, detail.find_missing, detail.find_truncated = find_description_lines(
            node.get("description") or "", find, find_context, description_limit
        )
        detail.description = ""
        detail.description_truncated = False
        detail.next_description_offset = None
        detail.description_hash = _description_hash(node.get("description"))
    elif focused:
        _focus_description(detail, node.get("description") or "", section, headings_only, description_limit)
    if include_description_hash:
        detail.description_hash = _description_hash(node.get("description"))
    await _add_blockers(client, project, [detail])
    if include_commits_behind:
        await _add_commits_behind(client, project, [detail])
    pipeline = node["headPipeline"]
    if not include_jobs or pipeline is None:
        return detail

    pipeline_id = detail.latest_pipeline_id
    if pipeline_id is None:
        raise ToolError("The pipeline ID format is invalid; expected a numeric pipeline GID.")  # noqa: TRY003

    jobs: list[dict[str, Any]] = []
    page = 1
    for _ in range(MAX_PAGES):
        page_jobs, next_page = await client.get_page(
            f"/projects/{quote(project, safe='')}/pipelines/{pipeline_id}/jobs",
            **{"scope[]": "failed", "per_page": 100, "page": page},
        )
        jobs.extend(page_jobs)
        if next_page is None:
            break
        page = next_page
    else:
        detail.jobs_complete = False

    if jobs:
        detail.failed_jobs = "\n".join(
            ["id\tname", *("\t".join((_cell(job["id"]), _cell(job["name"]))) for job in jobs)],
        )
    return detail


async def _fetch_compact_chunk(
    client: GitLabClient,
    project: str,
    iids: list[int],
    include_description: bool,
    include_activity: bool,
) -> list[dict[str, Any] | None]:
    """Fetch compact merge request nodes for one chunk of IIDs in one GraphQL query.

    Each IID gets its own alias (`mr_0`, `mr_1`, ...) inside the chunk. Returns one entry per IID in chunk
    order, where `None` means the merge request does not exist. Raises `ProjectNotFoundError` when the project
    is missing.
    """
    declarations = ["$fullPath: ID!", "$includeDescription: Boolean!", "$includeActivity: Boolean!"]
    variables: dict[str, Any] = {
        "fullPath": project,
        "includeDescription": include_description,
        "includeActivity": include_activity,
    }
    selections = []
    for index, iid in enumerate(iids):
        variable = f"iid{index}"
        declarations.append(f"${variable}: String!")
        variables[variable] = str(iid)
        selections.append(f"mr_{index}: mergeRequest(iid: ${variable}) {{ ...CompactMergeRequest }}")

    query = (
        f"query({', '.join(declarations)}) {{\n"
        "  project(fullPath: $fullPath) {\n"
        f"    {' '.join(selections)}\n"
        "  }\n"
        "}\n"
        f"{COMPACT_MERGE_REQUEST_FRAGMENT}"
    )
    data = await client.graphql(query, variables)
    if data["project"] is None:
        raise ProjectNotFoundError(project)
    return [data["project"][f"mr_{index}"] for index in range(len(iids))]


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def get_merge_requests(  # noqa: PLR0913, PLR0917 - each argument controls one optional detail.
    ctx: Context,
    project: Project,
    iids: Annotated[list[PositiveIid], Field(description="Positive merge request IIDs. Up to 20 unique IIDs.")],
    include_description: Annotated[bool, Field(description="True includes descriptions. Defaults to false.")] = False,
    description_limit: Annotated[
        int,
        Field(ge=0, le=DESCRIPTION_CAP, description="Maximum description length in characters, from 0 to 4000."),
    ] = DESCRIPTION_CAP,
    include_commits_behind: Annotated[
        bool,
        Field(
            description=(
                "Add commits_behind, the number of target branch commits missing from the source branch. "
                "One extra REST call per MR. Defaults to false."
            ),
        ),
    ] = False,
    include_activity: Annotated[
        bool,
        Field(
            description=(
                "Add updated_at, last_pushed_at, and last_activity. Costs 5 sequential REST calls per MR. "
                "Defaults to false."
            ),
        ),
    ] = False,
) -> MergeRequestBatch:
    """Return compact status for up to 20 merge requests, similar to `glab mr view`.

    IIDs are deduplicated in requested order. More than 20 raw IIDs are accepted when there are at most 20 unique
    values. Missing IIDs are listed separately. This compact result has no reviewers, changes, or discussion/thread
    indexes. Descriptions are skipped by default; set `include_description` to true to include up to 4000 characters.
    Set `description_limit` to zero to skip descriptions even when requested. Batches above 8 IIDs run as several
    sequential GraphQL queries. Blocked MRs include `blocked_by` IIDs, and `hidden_blockers` when some blockers are
    not visible to the token. With `include_commits_behind=true`, each open MR also gets `commits_behind`, read with
    one REST call per MR in sequence.

    With `include_activity=true`, each MR also gets `updated_at`, `last_pushed_at` (the newest diff version), and
    `last_activity` (the newest comment, system note, or label, state, or milestone change, with `at`, `by`, `kind`,
    and `summary`). Label-only changes may not move `updated_at`, so use `last_activity` for "what happened last".
    System notes that cross-reference, like "mentioned in !12", count as activity. Times are UTC to the second.
    These come from `glab api` `projects/:id/merge_requests/:iid/versions`, `/notes`, and
    `/resource_label_events`, `/resource_state_events`, and `/resource_milestone_events`. That is five sequential
    REST calls per MR, in any state. `activity_incomplete` is true when a read failed or an event list hit the page
    cap, so `last_activity` may not be the newest.
    """
    unique_iids = list(dict.fromkeys(iids))
    if not unique_iids:
        raise ToolError("Pass at least one merge request IID.")  # noqa: TRY003
    if len(unique_iids) > MAX_BATCH_MERGE_REQUESTS:
        raise ToolError("Pass no more than 20 unique merge request IIDs.")  # noqa: TRY003

    include_description = include_description and description_limit > 0
    client = get_client(ctx)
    nodes: list[dict[str, Any] | None] = []
    for chunk in batched(unique_iids, GRAPHQL_MR_CHUNK, strict=False):
        nodes.extend(await _fetch_compact_chunk(client, project, list(chunk), include_description, include_activity))

    merge_requests = []
    missing_iids = []
    for iid, node in zip(unique_iids, nodes, strict=True):
        if node is None:
            missing_iids.append(iid)
            continue
        merge_requests.append(
            _to_compact_detail(
                node,
                include_description=include_description,
                description_limit=description_limit,
            ),
        )
    await _add_blockers(client, project, merge_requests)
    if include_commits_behind:
        await _add_commits_behind(client, project, merge_requests)
    if include_activity:
        await _add_activity(client, project, merge_requests)
    return MergeRequestBatch(merge_requests=merge_requests, missing_iids=missing_iids)
