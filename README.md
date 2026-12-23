# Nexus ARC (Agentic Runtime Core)

**One product, two layers: the ARC core runtime and the Nexus Studio workspace**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

---

## What is Nexus ARC?

Nexus ARC (Agentic Runtime Core) and **Nexus Studio** are **one product**:

- **Nexus ARC** is the **core engine**: workflow orchestration, graph execution, connectors, credentials, audit trails, direct opt-in A2A endpoints, and the Unified MCP server.
- **Nexus Studio** is the **unified UI and control plane** (web, desktop, and CLI) over ARC.

It handles the orchestration work Nexus was built for:

- multi-step workflows and DAG execution
- stateful execution with checkpoints and human approval gates
- retries, timeouts, and fallback
- Git-native traceability through issues, comments, PRs, and reviews

And it provides the place where agents safely interact with real external systems and clients:

- **OAuth and credentialed integrations**
- **connector/adaptor logic for third-party APIs**
- **direct opt-in A2A endpoints** (`/api/a2a/agents/<id>`, `/api/a2a/workflows/<id>`) with multi-turn `contextId` chat
- **Unified MCP tools** (`a2a_list_targets`, `a2a_send_message`, `a2a_get_task`) and bridge endpoints for operator surfaces such as OpenClaw
- **policy, audit, and workflow-aware external actions**

### Why this matters

Most agent systems are good at prompting and bad at the boring but critical parts:

- credential storage
- token refresh
- permission boundaries
- provider-specific API quirks
- auditability of external actions
- routing external data into workflows safely

Nexus ARC is being shaped to own that layer.

### Git-native remains a core differentiator

Every important action can still become part of your durable development history:

- 🎯 **Issues** track what was requested and decided
- 💬 **Comments** preserve reasoning and handoffs
- 🔀 **Pull Requests** contain actual code changes
- ✅ **Reviews** create approval gates with full context
- 📊 **Git history** remains a permanent audit trail

### OpenClaw vs Nexus ARC

A useful mental model:

- **OpenClaw** = operator surface, chat UX, agent runtime
- **Nexus ARC** = workflows, connectors, credentials, audit, control plane

OpenClaw is where Jarvis talks to you.
Nexus ARC is where Jarvis gets safe, reusable access to authenticated systems.

### Current product shape

- ✅ **Nexus Studio workspace (UI)**: web, desktop, and CLI control plane over ARC core (`nexus studio --dir ./my-workspace`)
- ✅ **Workflow orchestration**: multi-step YAML and DAG execution with persistent state and checkpoints
- ✅ **Direct A2A & Unified MCP**: opt-in per-agent/workflow A2A endpoints with multi-turn `contextId` chat and MCP tools
- ✅ **Reliability**: retries, timeouts, graceful failure handling
- ✅ **Git-native auditability**: traceable artifacts in your dev platform
- ✅ **Bridge/operator control**: OpenClaw-friendly operator endpoints and optional headless bot adapters
- ✅ **Pluggable architecture**: storage, git platforms, notification systems
- 🚧 **Connector model**: explicit credential-aware integrations as first-class building blocks
- ✅ **LinkedIn connector foundation**: OAuth onboarding, stored auth status inspection, profile/me retrieval, and publishing now share a reusable client/service layer

**Think of it as Temporal meets GitHub Actions for AI agents — with an emerging credentialed integration layer for real-world automation.**

> 📖 **Documentation:**
> - [Studio guide](docs/STUDIO.md) - setup, providers and execution boundaries
> - [Studio release history](docs/STUDIO-RELEASE-NOTES.md) - versioned notes, historical evidence and release policy
> - [Usage Guide](docs/USAGE.md) - framework vs integration layer
> - [AI authoring skills](docs/STUDIO-AUTHORING-SKILLS.md) - generate and install Studio guides for Codex and Claude Code
> - [Architecture](docs/ARCHITECTURE.md) - current system split and historical evolution
> - [Connectors & Credentials](docs/CONNECTORS.md) - where OAuth, token storage, and third-party integrations belong
> - [OpenClaw Operator Surface](docs/OPENCLAW_OPERATOR_SURFACE.md) - how OpenClaw acts as a trusted control plane over Nexus ARC
> - [Plugin Architecture](docs/PLUGINS.md) - build and load Telegram/GitHub/AI integrations as plugins
> - [OpenClaw Release Guide](docs/OPENCLAW_RELEASE.md) - package Nexus ARC with the OpenClaw plugin
> - [Config Bootstrap Lifecycle](docs/CONFIG_BOOTSTRAP_LIFECYCLE.md) - explicit runtime startup order and singleton-test hooks
> - [Autofix Learning Contract](docs/AUTOFIX_LEARNING.md) - event schema, retry-guard behavior, and rollout
> - [Comparison with Google ADK, LangChain, and others](docs/COMPARISON.md)
> - [Positioning & Messaging](docs/POSITIONING.md)

---

## Quick Start

### Nexus Studio (UI over ARC core)

```sh
nexus studio --dir ./my-workspace
```

Open `http://127.0.0.1:5003` for Quick Build, conversations, saved agents, workflow
graphs, connections, tools, and activity history. Select Codex, Claude Code, GitHub
Copilot, Google Antigravity or OpenCode to use the installed official CLI and its
local account configuration, or choose the OpenAI or Anthropic API.
Provider usage limits and billing configuration still apply.
See the [Studio guide](docs/STUDIO.md) for setup and execution boundaries.

### Installation

```bash
# Install the core framework
pip install nexus-arc

# Install with Telegram + Discord runtimes and database support
pip install "nexus-arc[nexus-bot]"

# Or install a single runtime:
# pip install "nexus-arc[nexus-telegram-bot]"
# pip install "nexus-arc[nexus-discord-bot]"
```

For setting up the fully-featured interactive bot, see the [nexus-bot example](examples/nexus-bot/README.md) or run the
installer:

```bash
bash <(curl -s https://raw.githubusercontent.com/ghabs-org/nexus-arc/main/examples/nexus-bot/install.sh)
```

### Your First Workflow

```python
from nexus.core import WorkflowEngine, YamlWorkflowLoader
from nexus.adapters.storage.file import FileStorage

# Configure storage
storage = FileStorage(base_path="/var/lib/nexus")

# Create workflow engine
engine = WorkflowEngine(storage=storage)

# Load workflow definition using the new YAML loader
workflow = YamlWorkflowLoader.load("./workflows/feature_dev.yaml")

# Create and execute
await engine.create_workflow(workflow)
result = await engine.start_workflow(workflow.id)
```

### Define a Workflow (YAML)

```yaml
apiVersion: "nexus-arc/v1"
kind: "Workflow"
metadata:
  name: "Feature Development"
  version: "1.0.0"
timeout_seconds: 1800

steps:
  - id: triage
    agent_type: triage
    prompt_template: "Analyze this feature request and determine complexity"
    retry: 3

  - id: design
    agent_type: designer
    prompt_template: "Create technical design for this feature"
    condition: "triage.complexity == 'high'"
    retry: 2

  - id: implement
    agent_type: developer
    prompt_template: "Implement the feature according to spec"
    retry_policy:
      max_retries: 3
      backoff: exponential
```

A `condition` can compare values, combine them with `and`, `or` and `not`, look up earlier outputs, and use a few text functions. It never runs code. A step whose condition cannot be evaluated is skipped, and the audit log says why.

`timeout_seconds` applies per agent step for the whole workflow. See
[examples/workflows](examples/workflows/) for routes, tools, inputs and outputs.

---

## Features

### 🔄 Workflow State Machine

Track multi-step processes with automatic state persistence:

```python
# Workflows can be paused, resumed, or stopped
await engine.pause_workflow(workflow_id)
await engine.resume_workflow(workflow_id)

# Full audit trail
history = await engine.get_audit_log(workflow_id)
```

### 🤖 AI Provider Orchestration

Intelligent routing with automatic fallback:

```python
from nexus.adapters.ai import CopilotCLIProvider, ClaudeProvider, CodexCLIProvider
from nexus.core.orchestrator import AIOrchestrator

orchestrator = AIOrchestrator(
    providers=[
        CopilotCLIProvider(),
        ClaudeProvider(),
        CodexCLIProvider(),
    ],
    fallback_enabled=True
)

# Automatically picks best provider & falls back if rate-limited
result = await orchestrator.execute(
    agent_name="Architect", prompt="Review the design", workspace="."
)
```

### 🔌 Pluggable Adapters

Swap any component via configuration:

**Storage Backends**:

- `FileStorage` - JSON files (great for dev)
- `PostgreSQLStorageBackend` - Production database (`nexus-arc[postgres]`)

**Git Platforms**:

- `GitHubPlatform` - Issues, PRs, comments (API or `gh` CLI)
- `GitLabPlatform` / `GitLabCLIPlatform` - Issues, MRs, notes

**Notification Channels**:

- `TelegramNotificationPlugin` - Push notifications to chats
- `SlackNotificationChannel` - Thread-based updates
- `DiscordNotificationChannel` - Channel updates
- `OpenClawNotificationChannel` - OpenClaw operator bridge

**Interactive Clients**:

- `TelegramInteractivePlugin` - Two-way chat bot polling apps
- `DiscordInteractivePlugin` - Two-way chat bot via HTTP app commands

### 🛡️ Production-Ready Error Handling

- Exponential backoff with jitter
- Configurable retry limits per step
- Timeout detection & auto-kill
- User-friendly error messages
- Dead letter queue for failed workflows

### 📊 Monitoring & Metrics

Nexus Studio exposes Prometheus metrics at `/api/metrics` and OpenTelemetry (OTLP
JSON) traces for runs, tool calls and token usage, scoped to the requesting user.
See [Studio telemetry](docs/STUDIO-TELEMETRY.md).

---

## Architecture

```text
┌──────────────────────────────────────────────────────────────┐
│           Operator / Runtime Surfaces                        │
│      OpenClaw, CLI, webhooks, chat clients, automations     │
└────────────────────────────┬─────────────────────────────────┘
                             │
                             ▼
┌──────────────────────────────────────────────────────────────┐
│                  Nexus ARC Control Plane                     │
│  command bridge • operator APIs • workflow triggers         │
└────────────────────────────┬─────────────────────────────────┘
                             │
                             ▼
┌──────────────────────────────────────────────────────────────┐
│                Workflow & Policy Engine                      │
│  state machine • retries • timeouts • audit • routing       │
└───────────────┬───────────────────────────────┬──────────────┘
                │                               │
                ▼                               ▼
┌───────────────────────────────┐   ┌──────────────────────────┐
│ Connectors / Credential Layer │   │ Persistent State         │
│ OAuth • token storage • API   │   │ workflow state • audit   │
│ adapters • provider policies  │   │ logs • metrics           │
└───────────────┬───────────────┘   └──────────────────────────┘
                │
                ▼
┌──────────────────────────────────────────────────────────────┐
│        External Systems and AI Runtimes                      │
│ GitHub • GitLab • email • social APIs • AI providers        │
└──────────────────────────────────────────────────────────────┘
```

In practice:

- **OpenClaw** is the conversational/operator-facing surface
- **Nexus ARC** is the authenticated integration + workflow layer
- **connectors** are where third-party API auth and provider-specific logic belong
- **Git-native artifacts** remain the durable audit trail whenever the workflow is development-facing

---

## Use Cases

### Feature Development Workflow

Multi-agent workflow that creates traceable artifacts at each step:

```yaml
workflow: feature_development
trigger: issue_created (label: feature)
steps:
  - triage: Triage & scope
    → Adds comment with complexity analysis
  - designer: Technical design
    → Creates design doc, updates issue
  - code_reviewer: Implementation review
    → Reviews PR, comments with feedback
  - debug: Root cause analysis (if needed)
    → Investigates issues, suggests fixes
  - docs: Documentation update
    → Updates docs based on changes
```

**All agent decisions preserved in GitHub for future reference.**

### Code Review Automation

AI-powered review with full traceability:

```yaml
workflow: automated_review
trigger: pull_request_opened
steps:
  - SecurityAgent: Scan for vulnerabilities
    → Posts review comments on specific lines
  - PerformanceAgent: Check efficiency
    → Suggests optimizations in PR thread
  - StyleAgent: Enforce standards
    → Requests changes with explanations
```

**Every suggestion is a PR comment, not lost in logs.**

### Bug Fix Pipeline

End-to-end bug resolution with audit trail:

```yaml
workflow: bug_fix
trigger: issue_created (label: bug)
steps:
  - TriageAgent: Assess severity
    → Labels issue, sets priority
  - DiagnosticAgent: Root cause analysis
    → Comments with findings
  - FixAgent: Implement solution
    → Creates PR with fix
  - VerificationAgent: Test fix
    → Validates and approves PR
```

**Complete history from bug report to fix, all in GitHub.**

### Social Media Marketing Workflow

Automated content planning, review, and multi-platform publishing:

```yaml
workflow: social_media_marketing
trigger: campaign_brief (label: marketing)
steps:
  - triage: Classify & prioritize
    → Labels issue, sets priority
  - designer: Campaign design
    → Creates campaign architecture & platform plan
  - developer: Content implementation
    → Generates platform-specific drafts (X, LinkedIn, Discord)
  - reviewer: Quality review
    → Validates tone & channel formatting
  - compliance: Governance check
    → Ensures legal & safety compliance
  - deployer: Multi-platform publish
    → Publishes or schedules approved content
```

**Dry-run-first rollout with shared campaign context and platform-agnostic adapters.**

---

## Examples

See [examples/](./examples) directory:

- **workflows/** - Development, enterprise and social-publishing workflow definitions
- **agents/** - Agent definitions (triage, developer, reviewer, deployer and more)
- **nexus-bot/** - Full Telegram/Discord bot runtime and Studio example consumers
- **interactive_bot.py**, **discord_interactive_bot.py** - Minimal interactive chat bots
- **n8n/** - n8n integration

---

## Configuration

### YAML Config (`nexus.yaml`)

```yaml
version: "1.0"

adapters:
  storage:
    type: postgres # options: file, postgres
    storage_config:
      connection_string: ${DATABASE_URL}
      # storage_dir: ./data # required for type: file
  
  git:
    type: github
    repo: yourorg/yourrepo
    token: ${GITHUB_TOKEN}
```

### Environment Variables

```bash
# Required
DATABASE_URL=postgresql://user:pass@localhost/nexus
GITHUB_TOKEN=ghp_your_token

# Storage Configuration (Alternative to YAML)
NEXUS_STORAGE_BACKEND=postgres
NEXUS_STORAGE_DSN=postgresql://user:pass@localhost/nexus
NEXUS_STORAGE_DIR=./data
```

---

## Development

### Setup

```bash
git clone https://github.com/ghabs-org/nexus-arc
cd nexus-arc
python -m venv venv
source venv/bin/activate
pip install -e ".[dev]"
```

### Run Tests

```bash
pytest                    # Run all tests
pytest --cov             # With coverage
pytest -k test_workflow  # Specific test
```

### Code Quality

```bash
black .         # Format
ruff check .    # Lint
mypy nexus/     # Type check
```

---

## Roadmap

### v0.1 (Current)

- [x] Core workflow engine
- [x] File and PostgreSQL storage
- [x] GitHub, GitLab git platforms
- [x] Codex, Claude Code, Copilot, Antigravity, OpenCode, OpenAI and Anthropic providers
- [x] Telegram, Slack, Discord notifiers
- [x] Nexus Studio web workspace with workflow versioning and rollback

### v0.2 (Next)

- [ ] GraphQL API for workflow management
- [ ] Distributed execution (Celery/RQ)
- [ ] Workflow marketplace

### v1.0

- [ ] SLA guarantees
- [ ] Multi-tenancy
- [ ] RBAC & audit compliance
- [ ] Cloud-hosted offering

---

## Contributing

We welcome contributions! See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

**Good first issues**:

- Implement new adapters (Notion, Jira, Slack)
- Add example workflows
- Improve documentation
- Write integration tests

---

## License

Apache License 2.0 - see [LICENSE](LICENSE) for details.

---

## Support

- **Documentation**: https://nexus-arc.readthedocs.io *(Coming Soon! For now, see the `docs/` directory)*
- **Comparison Guide**: [vs Google ADK, LangChain, CrewAI](docs/COMPARISON.md)
- **Issues**: https://github.com/ghabs-org/nexus-arc/issues
- **Email**: info@ghabs.me

---

## Acknowledgments

Built with inspiration from:

- **Temporal** - Workflow orchestration patterns
- **Langchain** - AI tool composition
- **Prefect** - Developer experience
- **Original Nexus** - Real-world production validation

---

**Star ⭐ this repo if you find it useful!**
