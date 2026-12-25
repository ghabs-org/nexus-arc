# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added

- **Quick Build drafts without MCP** — `POST /api/quick-build` starts a draft with a plain web
  request, and `/api/quick-build/mcp` is an MCP address that offers only drafts and their
  status. Both need a Studio API token with the operator role and share request IDs with
  `create_quick_build` on `/api/mcp`, so a retry on another address never pays twice.
  `nexus.tools.studio_quick_build` is a ready-made client.

### Changed

- **Git events need configured accounts** — Nexus acts on issues, comments, commands and pull
  requests only from the numeric account IDs in `NEXUS_ALLOWED_GITHUB_IDS` and
  `NEXUS_ALLOWED_GITLAB_IDS`. Without a list it ignores them all and starts no agent for an
  issue. Include the account whose token Nexus uses. Agents get comments from these accounts in
  their prompt. A comment continues a workflow only as a structured step result or as a command
  from the issue's author.
- **Startup check only reports** — When the processor starts, it reports differences between
  issue comments and the stored workflow and no longer completes steps.
- **Git webhooks need a secret** — Without `WEBHOOK_SECRET`, or with the example value, the
  webhook refuses every event. It used to accept them from anyone who could reach it. Set
  `NEXUS_WEBHOOK_ALLOW_UNSIGNED=true` only for local tests.
- **Smaller bot image** — It no longer contains the NVIDIA packages, about 4 GB, and transcribes
  voice messages on the processor. Build with an empty `TORCH_INDEX_URL` to use a graphics card.
- **Bot image builds** — A change to the code no longer reinstalls the bot's packages, so later
  builds on the same machine are much shorter and add little to the disk.

### Fixed

- **Clear reason when a connection has no account** — Starting a run or a Quick Build draft
  with the shared MCP secret now says that it needs an API token and where to create one.
  Studio help explains the tokens, secrets and MCP addresses.
- **Calendar schedules in Quick Build** — Quick Build now proposes "every Friday at 17:00" as
  a calendar schedule with a time zone. It used "every 7 days", which moves by an hour when
  the clocks change.
- **Token use of shared Studio workers** — Codex, Claude Code and OpenCode replies carry
  their token counts again, so spending, token totals and monthly limits include them.
- **False alarm when the Telegram bot starts** — `NEXUS_STARTUP_TOOL_CHECK=false` skips the
  AI CLI check where agents run on another host. The host Compose file sets it and shares
  the framework's file storage with the bot.
- **`/doctor` in Telegram** — The command was listed but had no handler. The OpenClaw check
  now also looks on the machine it runs on, where it used to report a running gateway as
  not installed, and the reply names each problem it found.
- **Slow activation and constant load** — Studio read and checked every agent and workflow
  each time it needed one. It now reads only that one, and does not parse unchanged files
  again. Reviewing and activating a build no longer takes minutes, and an active scheduled
  build no longer keeps a CPU core busy.
- **Refresh from workspace** — Quick Build no longer refuses builds whose agents were saved
  before agents had a default agent card.
- **Command check at startup** — `/sessions` exists only in Telegram on purpose, so the bots
  no longer warn about it.
- **Routing feedback cards** — They are only sent to Telegram chats, no longer to agents.
- **Example interactive agent** — It starts again. Its unused `dependencies.py` is removed.

### Added

- **Checks before a Studio run starts** — An expired sign-in, a refused model or a missing
  worker image is named before the run is saved. See [Before a run starts](docs/STUDIO.md#before-a-run-starts).
- **Run alerts** — Studio can tell you through Telegram, Slack or Discord when a run needs
  approval, stops or finishes. The Studio image now includes the Telegram and Slack
  libraries this needs, and the guided connection setup can allow sending. See [Run alerts](docs/STUDIO.md#run-alerts).

- **Scheduled runs that cannot start** — Studio shows the reason under Schedules and in the
  approval inbox, and sends an alert, where it used to skip the run without a word. Sign-ins,
  models, the worker image and inactive resources are checked a day ahead. See
  [Runs that cannot start](docs/STUDIO-PROMPTS-SCHEDULES.md#runs-that-cannot-start).
- **Low memory and disk alert** — The Telegram bot warns once when less than 10% of the
  machine's memory, swap or disk space is free. Change the limit with
  `ALERT_LOW_RESOURCE_PERCENT`, or turn the check off with `0`.
- **Approval reminders** — An approval that nobody answers is announced again after 4 hours
  and then daily for up to a week. Each person can change this or turn it off.

## [1.1.0] - 2026-12-23

### Changed

- **Steps that need approval now wait for it** — A workflow pauses before a step marked
  `require_human_approval`, listed in `require_approval_for` or named in
  `monitoring.human_approval_gates`, until a person presses Approve. Deny stops the
  workflow and records who denied it and why. No answer keeps it waiting. Earlier
  versions only told the agent that approval was needed. The rule that a person merges
  the pull request is unchanged. See [Approval before a step](docs/WORKFLOWS.md#approval-before-a-step).
- **Finished Studio runs are removed after 90 days** — Owners can change this, preview it
  or turn it off. The first removal is a week after the update at the earliest. See
  [Finished runs](docs/STUDIO.md#finished-runs).
- **Studio totals are added up in the database** — Spending, token usage, metrics and the
  overview no longer load every record. Daily costs apply the long-context price per call.

### Fixed

- **Automatic model routing deadlines and status** — Studio accepts a router timeout
  of 1–120 seconds, defaulting to 20 seconds so classifier work can finish before
  fallback. Chat names the fallback provider while pending and says **Answered by**
  only after completion. The separate Nexus Router healthy-alternative fix requires
  that router's own update. See [routing behavior](docs/STUDIO-ROUTER.md).

### Added

- **Bundled Studio release notes** — Versioned product history, reconstructed historical
  entries with explicit evidence limits, a Release notes menu page, and verified
  release context for Studio assistant. New desktop versions require matching notes;
  the macOS updater uses those notes by default. See [release history policy](docs/STUDIO-RELEASE-NOTES.md).

- **Quick Build refresh and delete** — **Refresh from workspace** previews and then records edits made to a build's
  agents, workflows and resources outside Quick Build (changed resources become inactive until activation review;
  stuck drafts can be saved again). **Delete build** removes only the build record and leaves its resources as
  ordinary workspace items. Activation review accepts CLI workers' built-in web search for `:web_search`/`:research`
  when no search account is configured. See [docs/STUDIO-BUILD-LIFECYCLE.md](docs/STUDIO-BUILD-LIFECYCLE.md).
- **Built-in web search for CLI workers** — In shared mode without `research.search`, agents granted `:web_search`
  or `:research` on Codex, Claude Code or OpenCode subscription workers (including workflow steps) use the worker's
  own web search and fetch at the `web` tool level instead of failing. See
  [docs/STUDIO-DATA-WORKERS.md](docs/STUDIO-DATA-WORKERS.md#search-without-a-configured-account).
- **Knowledge projects linked to server folders** — Link up to four Workspace files folders (docs, source code)
  to a knowledge project and run **Sync now**: new and changed files become private artifact revisions indexed in one
  `knowledge-sync` task, deleted files leave search while earlier citations stay pinned. Builder role required; bounded
  to 1000 files and 64 MiB per sync. See [docs/STUDIO-KNOWLEDGE-FOLDERS.md](docs/STUDIO-KNOWLEDGE-FOLDERS.md).
- **Social Platform Adapter Layer** — Implemented a robust, idempotent, and secure mechanism for multi-platform content distribution. This includes concrete Python implementations of the `SocialPlatformAdapter` protocol for Discord, X (Twitter), LinkedIn, and Meta (Facebook/Instagram). Key features include:
    - **Platform-Specific Validation** for character limits, thread logic, and rich link metadata.
    - **Campaign Context & State Model** extensions for tracking `campaign_id`, `objective`, and `content_bundle`.
    - **Idempotency & Retry Logic** using `(campaign_id, platform, scheduled_time_utc)` composite keys and exponential backoff with jitter.
    - **Encrypted Credential Management** for requester-scoped OAuth tokens.
    - **Approval Gates** for `reviewer` and `compliance` agents to block live publishing on formatting or regulatory violations.
    Documented in [ADR-085](docs/ADR-085-Social-Platform-Adapters.md) ([#123](https://github.com/ghabs-org/nexus-arc/issues/123)).
- **Social Media Marketing Workflow Design** — Designed a new workflow for automated social media content creation,
  approval, and multi-platform publishing. This includes a technical design
  document ([docs/DESIGN-Social-Media-Marketing-Workflow.md](docs/DESIGN-Social-Media-Marketing-Workflow.md)), an
  Architecture Decision Record ([ADR-084](docs/ADR-084-Social-Media-Marketing-Workflow.md)), and a selectable workflow
  definition ([examples/workflows/social_media_marketing_workflow.yaml](examples/workflows/social_media_marketing_workflow.yaml)).
  The workflow reuses existing enterprise agents (`triage`, `designer`, `developer`, `reviewer`, `compliance`,
  `deployer`, `writer`, `finalizer`) and supports platform-agnostic campaign management with dry-run-first publishing
  controls ([#119](https://github.com/ghabs-org/nexus-arc/issues/119)).
- **WebSocket Agent State Streaming** — Implemented a WebSocket-based streaming mechanism to push agent state changes
  directly to the Live Visualizer. This replaces poll-on-refresh with instantaneous updates via Socket.IO, supporting
  `step_status_changed`, `workflow_completed`, and live `mermaid_diagram` updates as required by
  ADR-083 ([#117](https://github.com/ghabs-org/nexus-arc/issues/117)).
- **Telegram Live Workflow Watch (`/watch`)** — Added a `/watch` command to the Telegram bot that subscribes to live
  workflow events from the `/visualizer` Socket.IO namespace and relays them to chat in real time. Supports
  `step_status_changed`, `workflow_completed`, and optional `mermaid_diagram` digest events. Includes
  exponential-backoff reconnect, dedup/throttle controls, and backend-safe subscription persistence for both
  `filesystem` and `postgres` storage modes. Feature is gated behind `NEXUS_TELEGRAM_WATCH_ENABLED`. Documented in
  ADR-089 ([#106](https://github.com/ghabs-org/nexus-arc/issues/106)).
- **Universal Nexus Identity (UNI)** — Refactored `UserManager` to use a platform-agnostic identity system. Users are
  now assigned a unique `nexus_id` (UUID4) and can link multiple platform identities (Telegram, Discord, etc.) to a
  single profile. This enables seamless profile synchronization and task history tracking across all supported chat
  platforms ([#86](https://github.com/ghabs-org/nexus-arc/issues/86)).
- **UNI Account Linking Safety** — `UserManager.link_identity` now prevents "identity hijacking" by rejecting re-binding
  attempts if a platform identity is already linked to a different `nexus_id`.
- **UNI Migration Logic** — Added automatic migration for legacy `telegram_id`-keyed user data to the new UNI format,
  ensuring no loss of tracking history during the transition.
- **Feature Registry & Ideation Dedup (Telegram Bot)** — Added `FeatureRegistryService` to the Telegram bot to track
  implemented features per project and suppress duplicate ideation suggestions. Supports both filesystem and PostgreSQL
  backends via `NEXUS_STORAGE_BACKEND`. Includes manual operator commands (`/feature_done`, `/feature_list`,
  `/feature_forget`) and automatic ingestion from workflow completion
  summaries ([#88](https://github.com/ghabs-org/nexus-arc/issues/88)).
- **Slack Integration** — Added first-class Slack support via `SlackEventHandlerPlugin` (EventBus subscriber for 7
  workflow lifecycle events, mrkdwn formatting) and `SlackInteractivePlugin` (Socket Mode via `slack-bolt`; no public
  URL required). Adds `SlackNotificationChannel` adapter. Requires `slack-bolt>=1.18` optional dependency (
  `pip install nexus-arc[slack]`) ([#82](https://github.com/ghabs-org/nexus-arc/issues/82)).
- **Configurable Storage Adapters** — Introduced a unified configuration mechanism for storage backends (File and
  PostgreSQL) via `WorkflowStateEnginePlugin`. Users can now switch backends using the `storage_type` configuration key
  or the `NEXUS_STORAGE_BACKEND` environment variable ([#65](https://github.com/ghabs-org/nexus-arc/issues/65)).
- **PostgreSQL Environment Variable Support** — Added `NEXUS_STORAGE_DSN` for secure PostgreSQL connection management,
  avoiding plaintext credentials in configuration files.
- **YAML Workflow Orchestration** — Introduced `YamlWorkflowLoader` for loading and validating workflow definitions from
  YAML. This enables complex multi-step AI workflows with support for parallel execution, conditional branching, and
  retry policies ([#62](https://github.com/ghabs-org/nexus-arc/issues/62)).
- **Schema Validation** — `YamlWorkflowLoader` performs comprehensive schema validation before instantiation, ensuring
  `agent_type`, `retry_policy`, and `parallel` groups are correctly defined.
- **Retry Policies in YAML** — Workflow steps can now define a `retry_policy` block in YAML, supporting `max_retries`,
  `backoff` strategy (exponential, linear, constant), and `initial_delay`.
- **Parallel Step Execution Foundation** — Added `parallel` field to YAML step definitions and
  `WorkflowStep.parallel_with` to the core model. Introduced `WorkflowEngine.get_runnable_steps()` to identify steps
  that can be executed concurrently.
- **Enhanced YAML Loading** — `YamlWorkflowLoader` exported via `nexus.core` for a cleaner public API. Support for
  `strict` mode to promote schema warnings to errors during loading.
- **OpenClaw Control Plane Integration (Planning Slice)** — Produced a phased implementation plan for the Nexus ↔ OpenClaw integration. Covers four pillars: (1) `WorkflowNotificationPayload` v1 rich notification envelope dispatched by `nexus/adapters/notifications/openclaw.py`; (2) stable session affinity via `nexus::workflow:<id>` keys stored in `WorkflowState.metadata`; (3) reply-to-workflow routing via `POST /api/v1/bridge/openclaw/reply` (requires auth + replay protection before merge); (4) `PlanModeSummary` dataclass for plan-mode dry-run output. ADR documented in [ADR-086](docs/ADR-086-OpenClaw-Control-Plane-Integration.md). Phase 1 implementation tasks defined and prioritised. Compliance blockers: bridge endpoint auth + TLS enforcement required before Phase 2 ship ([#130](https://github.com/ghabs-org/nexus-arc/issues/130)).
- **Social Media Marketing Workflow Design** — Designed a new workflow for automated social media content creation, approval, and multi-platform publishing. This includes a technical design document ([docs/DESIGN-Social-Media-Marketing-Workflow.md](docs/DESIGN-Social-Media-Marketing-Workflow.md)), an Architecture Decision Record ([ADR-084](docs/ADR-084-Social-Media-Marketing-Workflow.md)), and a selectable workflow definition ([examples/workflows/social_media_marketing_workflow.yaml](examples/workflows/social_media_marketing_workflow.yaml)). The workflow reuses existing enterprise agents (`triage`, `designer`, `developer`, `reviewer`, `compliance`, `deployer`, `writer`, `finalizer`) and supports platform-agnostic campaign management with dry-run-first publishing controls ([#119](https://github.com/ghabs-org/nexus-arc/issues/119)).
- **WebSocket Agent State Streaming** — Implemented a WebSocket-based streaming mechanism to push agent state changes directly to the Live Visualizer. This replaces poll-on-refresh with instantaneous updates via Socket.IO, supporting `step_status_changed`, `workflow_completed`, and live `mermaid_diagram` updates as required by ADR-083 ([#117](https://github.com/ghabs-org/nexus-arc/issues/117)).
- **Telegram Live Workflow Watch (`/watch`)** — Added a `/watch` command to the Telegram bot that subscribes to live workflow events from the `/visualizer` Socket.IO namespace and relays them to chat in real time. Supports `step_status_changed`, `workflow_completed`, and optional `mermaid_diagram` digest events. Includes exponential-backoff reconnect, dedup/throttle controls, and backend-safe subscription persistence for both `filesystem` and `postgres` storage modes. Feature is gated behind `NEXUS_TELEGRAM_WATCH_ENABLED`. Documented in ADR-089 ([#106](https://github.com/ghabs-org/nexus-arc/issues/106)).
- **Universal Nexus Identity (UNI)** — Refactored `UserManager` to use a platform-agnostic identity system. Users are now assigned a unique `nexus_id` (UUID4) and can link multiple platform identities (Telegram, Discord, etc.) to a single profile. This enables seamless profile synchronization and task history tracking across all supported chat platforms ([#86](https://github.com/ghabs-org/nexus-arc/issues/86)).
- **UNI Account Linking Safety** — `UserManager.link_identity` now prevents "identity hijacking" by rejecting re-binding attempts if a platform identity is already linked to a different `nexus_id`.
- **UNI Migration Logic** — Added automatic migration for legacy `telegram_id`-keyed user data to the new UNI format, ensuring no loss of tracking history during the transition.
- **Feature Registry & Ideation Dedup (Telegram Bot)** — Added `FeatureRegistryService` to the Telegram bot to track implemented features per project and suppress duplicate ideation suggestions. Supports both filesystem and PostgreSQL backends via `NEXUS_STORAGE_BACKEND`. Includes manual operator commands (`/feature_done`, `/feature_list`, `/feature_forget`) and automatic ingestion from workflow completion summaries ([#88](https://github.com/ghabs-org/nexus-arc/issues/88)).
- **Slack Integration** — Added first-class Slack support via `SlackEventHandlerPlugin` (EventBus subscriber for 7 workflow lifecycle events, mrkdwn formatting) and `SlackInteractivePlugin` (Socket Mode via `slack-bolt`; no public URL required). Adds `SlackNotificationChannel` adapter. Requires `slack-bolt>=1.18` optional dependency (`pip install nexus-arc[slack]`) ([#82](https://github.com/ghabs-org/nexus-arc/issues/82)).
- **Configurable Storage Adapters** — Introduced a unified configuration mechanism for storage backends (File and PostgreSQL) via `WorkflowStateEnginePlugin`. Users can now switch backends using the `storage_type` configuration key or the `NEXUS_STORAGE_BACKEND` environment variable ([#65](https://github.com/ghabs-org/nexus-arc/issues/65)).
- **PostgreSQL Environment Variable Support** — Added `NEXUS_STORAGE_DSN` for secure PostgreSQL connection management, avoiding plaintext credentials in configuration files.
- **YAML Workflow Orchestration** — Introduced `YamlWorkflowLoader` for loading and validating workflow definitions from YAML. This enables complex multi-step AI workflows with support for parallel execution, conditional branching, and retry policies ([#62](https://github.com/ghabs-org/nexus-arc/issues/62)).
- **Schema Validation** — `YamlWorkflowLoader` performs comprehensive schema validation before instantiation, ensuring `agent_type`, `retry_policy`, and `parallel` groups are correctly defined.
- **Retry Policies in YAML** — Workflow steps can now define a `retry_policy` block in YAML, supporting `max_retries`, `backoff` strategy (exponential, linear, constant), and `initial_delay`.
- **Parallel Step Execution Foundation** — Added `parallel` field to YAML step definitions and `WorkflowStep.parallel_with` to the core model. Introduced `WorkflowEngine.get_runnable_steps()` to identify steps that can be executed concurrently.
- **Enhanced YAML Loading** — `YamlWorkflowLoader` exported via `nexus.core` for a cleaner public API. Support for `strict` mode to promote schema warnings to errors during loading.

### Changed

- `WorkflowDefinition.from_dict()` now parses `retry_policy.max_retries` from YAML into `WorkflowStep.retry`, while
  maintaining backward compatibility for explicit `retry` integer fields.
- `WorkflowStep` model updated with `parallel_with: List[str]` field to track concurrent execution dependencies.

### Security

- **Safe YAML Loading** — All YAML loading now exclusively uses `yaml.safe_load()` to prevent arbitrary code execution
  vulnerabilities from untrusted YAML content.

---

_Generated by @Writer — nexus-arc
issues [#62](https://github.com/ghabs-org/nexus-arc/issues/62), [#119](https://github.com/ghabs-org/nexus-arc/issues/119)_
