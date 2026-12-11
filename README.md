# gitlab-mcp 🦊

An MCP server for GitLab developer workflows.

🚧 Work in progress. Features and APIs may change.

## Prerequisites

- Install `uv` and Python 3.15 or newer.
- See [Authentication 🔐](#authentication-) for token options and scopes.
- By default, export `GITLAB_TOKEN` before starting your client. Linux users can instead select the keyring option below. `GITLAB_URL` defaults to `https://gitlab.com`.

```sh
export GITLAB_TOKEN="<your-gitlab-access-token>"
# Optional, for a self-hosted GitLab instance:
export GITLAB_URL="https://gitlab.example.com"
```

## Tool profiles 🧰

Set `GITLAB_MCP_PROFILE` in the server environment before launch. Restart the server after changing it.

| Profile | Tool catalog |
| --- | --- |
| `full` (default) | All tools, including `get_snippet` and `get_snippet_file`. |
| `compact` | Replaces snippet reads with `read_snippet`, job reads with `inspect_job`, and pipeline creation with `start_pipeline`; uses batch tools for landing and thread replies. |

Empty or unknown profile values are rejected.

The compact `read_snippet` and `inspect_job` tools advertise generic object output schemas, but their runtime payloads preserve the corresponding full response shapes.

In compact, `start_pipeline` requires `target="ref"` with `ref` and optional environment `variables`, or `target="merge_request"` with `iid`. A branch pipeline does not satisfy the MR pipeline gate. The expected SHA preflight is not atomic; `validate_only` skips the write. An observed active MR pipeline is refused but this is not a concurrency guarantee. Check GitLab before retrying an unknown or unverified write.

In compact, use `land_merge_requests` with a one-item list for one merge request, or up to 20 items for a batch. Its response is a `results` list with per-item status and landing details, not the scalar landing response available in full. Check both the status and the nested landing result.

For thread replies or resolutions in compact, use `reply_to_threads` with a one-item list for one thread or up to 20 items for a batch. The response has per-item results rather than the full profile's scalar reply response. Even a singleton adds best-effort per-merge-request post-write summary reads; read failures do not undo writes. `resolve_open_threads` remains available separately.

## Authentication 🔐

For personal interactive use, a personal access token is recommended. Choose the smallest suitable token role, resource scope, and API scope.

| Token type | Permissions and use | Documentation |
| --- | --- | --- |
| Personal access token | User permissions, for personal use | [Personal access tokens](https://docs.gitlab.com/user/profile/personal_access_tokens/) |
| Project access token | One project, for scoped automation | [Project access tokens](https://docs.gitlab.com/user/project/settings/project_access_tokens/) |
| Group access token | A group and its projects, for broader scoped automation | [Group access tokens](https://docs.gitlab.com/user/group/settings/group_access_tokens/) |

Use `read_api` for read-only tools, including REST and GraphQL queries. Use `api` only when you need write tools for comments, edits, approvals, or merges. Scopes cannot exceed the permissions of the user or bot. See [GitLab token scopes](https://docs.gitlab.com/security/tokens/access_token_scopes/) for details. Project and group token availability depends on your GitLab tier and instance policy. All supported token types use the same `GITLAB_TOKEN` environment variable.

The server does not use OAuth or browser sign-in. SSH keys, deploy tokens, and CI job tokens are not supported for its REST and GraphQL authentication. Keep literal tokens out of checked-in or shared client configs, avoid putting real secrets in shell history, and use a short expiration with regular rotation or revocation.

### Linux: use an existing glab keyring entry

Instead of passing `GITLAB_TOKEN`, set these two variables in the **MCP server environment** and restart the server:

```sh
export GITLAB_SECRET_TOOL_ATTRIBUTES='{"service":"glab:gitlab.example.com:token","username":""}'
export GITLAB_URL='https://gitlab.example.com'
```

This example is equivalent to `secret-tool lookup service 'glab:gitlab.example.com:token' username ''`. Use the exact attribute names and string values of your entry, including empty values. **Set `GITLAB_URL` to the instance that issued the token**: the attributes select a credential, not its destination. If your client only forwards named variables, forward `GITLAB_SECRET_TOOL_ATTRIBUTES` and `GITLAB_URL` instead of `GITLAB_TOKEN`.

At startup the server needs `secret-tool` on its `PATH` and access to the user's Secret Service session and unlocked keyring. When attributes are set, the server ignores `GITLAB_TOKEN` even if lookup fails. Leave `GITLAB_SECRET_TOOL_ATTRIBUTES` unset to keep using `GITLAB_TOKEN`.

Merge the relevant server configuration below into your existing configuration, preserving unrelated settings.

<details>
<summary>Codex</summary>

Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.gitlab]
command = "uvx"
args = ["--from", "git+https://github.com/major/gitlab-mcp.git", "gitlab-mcp"]
env_vars = ["GITLAB_TOKEN", "GITLAB_URL"]
```

See the [Codex MCP documentation](https://developers.openai.com/codex/mcp).

</details>

<details>
<summary>Claude Code</summary>

Add this to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "gitlab": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/major/gitlab-mcp.git", "gitlab-mcp"],
      "env": {
        "GITLAB_TOKEN": "${GITLAB_TOKEN}",
        "GITLAB_URL": "${GITLAB_URL:-https://gitlab.com}"
      }
    }
  }
}
```

Start Claude Code from the shell where the token is exported. Approve the project server when prompted, then run `/mcp` to check its status. See the [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp).

</details>

<details>
<summary>OpenCode v2</summary>

Add this to your project's `opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "gitlab": {
        "type": "local",
        "command": ["uvx", "--from", "git+https://github.com/major/gitlab-mcp.git", "gitlab-mcp"],
        "environment": {
          "GITLAB_TOKEN": "{env:GITLAB_TOKEN}"
        }
      }
    }
  }
}
```

For a self-hosted GitLab instance, add `"GITLAB_URL": "{env:GITLAB_URL}"` to the `environment` object and export `GITLAB_URL` in the shell before starting OpenCode. Run `opencode mcp list` to verify the server. See the [OpenCode v2 MCP server documentation](https://opencode.ai/v2/docs/mcp-servers).

</details>

<details>
<summary>Goose</summary>

Merge this into `~/.config/goose/config.yaml` on Linux or macOS:

```yaml
extensions:
  gitlab:
    name: GitLab
    cmd: uvx
    args:
      - --from
      - git+https://github.com/major/gitlab-mcp.git
      - gitlab-mcp
    enabled: true
    type: stdio
    timeout: 300
```

Run `goose session` from a shell with `GITLAB_TOKEN` exported, and optionally `GITLAB_URL` for a self-hosted instance, as described in [Prerequisites](#prerequisites). The extension inherits these environment variables, so do not add literal secrets to the YAML file. Start a new session after changing the configuration. Verified with Goose CLI 1.56.0 on 2026-10-26. See the [Goose extensions documentation](https://github.com/aaif-goose/goose/blob/v1.56.0/documentation/docs/getting-started/using-extensions.md).

</details>

## Tools 🛠️

| Tool | Purpose |
| --- | --- |
| `api_get` | Read selected fields from allowlisted project, member, merge request commit, or repository file resources. |
| `create_issue` | Create a project issue with verified labels and an optional inline or server-local file description. |
| `create_merge_request` | Create a merge request from existing branches with optional labels, assignees, and blockers. |
| `create_merge_request_note` | Add a top-level merge request comment from inline text or a server-local file. |
| `create_merge_request_pipeline` | Start a merge request pipeline after checking the MR head SHA, for example after a retarget. |
| `create_pipeline` | Create a pipeline for a ref after checking its expected commit SHA. |
| `create_snippet` | Create a personal or project snippet with bounded files. |
| `create_todo` | Create a to-do for a supported target. |
| `create_work_item_note` | Add a project or group work item comment from inline text or a server-local file. |
| `delete_snippet` | Delete a personal or project snippet. |
| `edit_merge_request_description` | Preview and apply guarded text replacements; optionally omit response hashes independently of the diff. |
| `edit_merge_request_note` | Edit an existing discussion note with a body hash guard and post-write verification. |
| `edit_work_item_description` | Apply guarded text replacements or edit a selected table cell in a work item description. |
| `get_current_user` | Return the username and ID of the user who owns the GitLab token. |
| `get_job` | Read a runner job's status, timing, failure reason, and runner metadata. |
| `get_job_artifact` | Read a bounded UTF-8 text prefix from a known job artifact path. |
| `inspect_job` (compact only) | Read job metadata, artifact text, or an artifact tree. |
| `start_pipeline` (compact only) | Start a ref or merge request pipeline after a SHA preflight. |
| `get_job_log` | Read a bounded job log view, such as its tail, search results, or failure markers. |
| `get_merge_request` | Read merge request details, or recheck compact status with an optional head-pipeline stage summary. |
| `get_merge_request_diff` | List changed files or read selected merge request patches, optionally compared with an earlier version. |
| `get_merge_request_note` | Read one merge request note body in bounded pages, such as the rest of a cut thread note. |
| `get_merge_request_threads` | Read review threads and status for one or more merge requests; `state="all"` summarizes resolved threads by default. |
| `get_merge_requests` | Read compact status, and optionally last push and last activity, for up to 20 merge requests. |
| `get_pipeline` | Read pipeline metadata and one page of its jobs. |
| `get_pipeline_failures` | List failed runner and build jobs with optional diagnostic log excerpts. |
| `get_pipeline_test_report` | Read pipeline test suite summaries or failed and errored test cases. |
| `get_snippet` | Read compact snippet metadata and file paths. |
| `get_snippet_file` | Read bounded UTF-8 snippet file content. |
| `get_work_item` | Read a project or group work item and selected description content. |
| `get_work_item_note` | Read a scoped human note body in bounded pages with a full-body hash. |
| `land_merge_request` | Merge one merge request or cancel its queued merge. |
| `land_merge_requests` | Merge or cancel up to 20 merge requests in order. |
| `list_initial_review_queue` | Find open project merge requests you did not author or comment on, including drafts, and report unchecked candidates separately. |
| `list_job_artifacts` | List one page of a job's artifact tree. |
| `list_labels` | List project and ancestor-group labels or check requested label names. |
| `list_merge_requests` | List project merge requests with optional filters. |
| `unresolved-merge-requests` | Find your open MRs across projects with an unresolved review thread or an unanswered plain comment. |
| `list_merge_train` | List active merge train entries. |
| `list_pipeline_schedules` | List one page of a project's pipeline schedules. |
| `list_pipelines` | List one page of project, merge request, or schedule pipelines. |
| `list_re_review_queue` | Find open project merge requests with an author push or reply after your latest review comment. |
| `list_snippets` | List one page of personal, visible, public, or project snippets. |
| `list_todos` | List one bounded page of your to-dos. |
| `list_work_item_notes` | Read a bounded page of human notes and their IDs for a work item. |
| `post_review_notes` | Validate or post review notes (inline, or loaded from a `body_dir` of front-matter note files), cache bodies and position-only checks in one batch, and preview notes or cached body overrides in server-local Markdown. On a stale head, report what changed and keep the batch for re-validation on the new head. |
| `reply_to_thread` | Reply to or resolve one merge request review thread. |
| `reply_to_threads` | Reply to or resolve up to 20 review threads in order. |
| `resolve_open_threads` | Resolve open review threads on one merge request. |
| `retry_ci` | Retry a failed or canceled CI job or pipeline after checking its expected SHA. |
| `update_merge_request` | Comment on, close, or reopen a merge request, or update its details, people, labels, blockers, approval, or rebase status. |
| `update_snippet` | Update snippet metadata or file contents. |
| `update_todo` | Mark a to-do done or restore it. |
