# How MissionCache compares

MissionCache sits at the intersection of three categories that usually ship as separate tools: task management, context preservation, and analytics. Here is an honest look at how MissionCache stacks up against the current field, grouped by category so you can jump to the tool you already know.

## vs. Task and project management

For readers who know the Anthropic Productivity Plugin or [Taskmaster AI](https://github.com/eyaltoledano/claude-task-master):

| Capability | MissionCache | Productivity Plugin | Taskmaster AI |
|---|---|---|---|
| Auto task decomposition from PRD | manual (Claude-assisted) | manual | yes (dependency-aware) |
| Plan + context + tasks files per project | yes | partial (tasks only) | partial (PRD and tasks, no context file) |
| Parallel lanes sharing one context, separate task lists | yes (forks) | no (tasks only, no context file to share) | partial (tags give separate lists, no shared context file) |
| Resume project across sessions | yes (`/missioncache:load`) | yes (workplace memory) | yes (task files in `.taskmaster/`) |
| Time tracking per task | yes (heartbeats) | no | no |
| Local dashboard | yes (web, analytics) | yes (HTML Kanban) | no |
| Build/test gates on task close | no | no | partial (`tm loop` presets run tests or lint after each task) |
| Multi-IDE support | Claude Code, Codex, OpenCode, VSCode, Grok Build (MCP) | Cowork-first | Cursor, Windsurf, VS Code, Claude Code, Codex and more (MCP) |
| License | MIT | Anthropic official | MIT + Commons Clause |

**Honest takeaway:** Taskmaster is stronger at PRD decomposition and at working across multiple IDEs. It can also run the task list for you: `tm loop` starts Claude Code on each task in dependency order, which missioncache leaves to Claude Code's own `/loop` and `/goal`. Its tags also give you a separate task list per lane, which is half of what a fork does. What it does not give you is a shared context layer that those lanes read and write together, so each lane still keeps its own copy of what you know. The Productivity Plugin is the simplest official option, with a Kanban board and workplace memory, and it ships from Anthropic. MissionCache is the only one of the three with per-project time tracking and a local analytics dashboard in the same tool, and the only one where separate task lists per lane and one shared layer under them come together.

## vs. Memory and context preservation

For readers who know [claude-mem](https://github.com/thedotmack/claude-mem) or [MemPalace](https://www.mempalace.tech/):

| Capability | MissionCache | claude-mem | MemPalace |
|---|---|---|---|
| Unit of organization | Projects | Observations per project, taken from sessions | Wings, rooms (domains) |
| Capture mode | On compaction + `/missioncache:save` | Auto, a second agent takes notes on each tool call | Auto every 15 messages |
| Storage | Human-editable markdown | SQLite with keyword and vector search | Structured memory palace |
| Project-scoped state | yes (plan, context, tasks) | partial | partial (wings can be projects) |
| Task checklists with progress | yes | partial (My Work tracks live requests and handoffs, no project checklist) | no |
| Parallel lanes sharing one context, separate task lists | yes (forks) | no (no task lists) | no (no task lists) |
| Time tracking | yes | no | no |
| Dashboard | yes | yes (web viewer and My Work) | no |
| Cross-domain recall across projects | partial | yes | yes (by design) |

**Honest takeaway:** claude-mem and MemPalace are genuinely better than missioncache at cross-project memory recall. They auto-capture and query across everything you have ever worked on. claude-mem's notes are written by a second model, either on your own plan or on its paid hosted note-taker. MissionCache is better at project-scoped state: what is the plan for *this* project, what have I decided, what is the task list, how much time have I spent, what is next. Recall and forks sit on different axes and do not compete. Recall is a search over work you have already done. A fork is a live file that two currently-running projects share as a write target, and each one is told when the other changed it. claude-mem has the memory without the task lists, Taskmaster's tags have the task lists without the shared layer, and a fork is both at once. They compose. You can reasonably run missioncache alongside a memory layer: MemPalace or claude-mem for long-term cross-project recall, missioncache for the project you are actively building.

## vs. Execution and methodology frameworks

For readers who know [Superpowers](https://github.com/obra/superpowers) or [Spec Kit](https://github.com/github/spec-kit):

| Capability | MissionCache | Superpowers | Spec Kit |
|---|---|---|---|
| What it is | Project system | Methodology / skills framework | Toolkit of processes and templates (from GitHub) |
| Prescribes a methodology | no (flexible) | yes (brainstorm, plan, TDD, review, finish) | yes by default (spec, plan, tasks, implement), or bring your own |
| Runs tasks on its own | no (defers to Claude Code's `/loop` and `/goal`) | yes (a fresh subagent per task, reviewed after each) | partial (you run each step and review it, workflows can automate steps) |
| Context preservation across sessions | yes (plan/context/tasks files) | partial (design doc and plan files, no session state) | partial (spec, plan and task files per feature) |
| Parallel lanes sharing one context, separate task lists | yes (forks) | partial (a git worktree per branch, no shared context file) | partial (a task list per feature under one project constitution) |
| Time tracking | yes (per project) | no | no |
| Dashboard | yes | no | no |
| Statusline integration | yes | no | no |
| Composable with missioncache | N/A | yes (Superpowers skills inside a missioncache project) | yes (specs live in the repo, project state in missioncache) |

**Honest takeaway:** Superpowers and Spec Kit both tell the agent how to work. Superpowers does it with skills that fire on their own and work through a plan with subagents. Spec Kit carries a spec through a plan, tasks and code. Neither keeps project state beyond the files it writes, and neither tracks time or has a dashboard. Both **compose with missioncache**: follow their process inside a missioncache project, and missioncache keeps the plan, the decisions, task progress and time. MissionCache does not run tasks on its own. For autonomous runs it defers to Claude Code's `/loop`, `/goal` and Agent Teams.

## vs. native Claude Code features

For readers coming from [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams), the native statusline, or Claude's built-in analytics:

| Capability | MissionCache | Agent Teams | Native Statusline | Native Analytics |
|---|---|---|---|---|
| Status | Stable | Experimental (v2.1.32+) | Stable | GA (Teams / Enterprise) |
| Zero install | no (plugin) | yes | yes | yes |
| Persistent project state between invocations | yes (plan, context, tasks files) | no | N/A | no |
| Task list with dependencies | yes (numbered and in order, shown as a graph in the dashboard) | yes (flat, shared) | N/A | no |
| Parallel lanes sharing one context, separate task lists | yes (forks) | no (one flat shared task list, no persistent state) | N/A | no |
| Multi-session orchestration | no (defers to Agent Teams, `/loop` and `/goal`) | yes (2 to 16 sessions) | N/A | no |
| Time tracking per project | yes (heartbeats, JSONL merge) | no | no | no (contribution metrics only) |
| Local dashboard with analytics | yes | no | N/A | cloud-only |
| Project-aware statusline | yes (OSC 8 deep links into dashboard) | no | generic (model, tokens, git) | N/A |
| Self-hosted | yes | yes | yes | no |
| Available to individual users | yes | yes | yes | Teams / Enterprise plans only |

**Honest takeaway:** Agent Teams is the native way to run Claude across multiple sessions, and MissionCache does not compete there: for autonomous runs it defers to Agent Teams, `/loop` and `/goal`. Agent Teams' strengths are zero install and improving with every Claude Code release - that is a real risk to missioncache over time. Its current limits: it is still experimental, it has no persistent state between invocations, no dashboard, no time tracking, no per-task analytics, and a 16-session ceiling. Native analytics is GitHub-scoped, cloud-hosted, and only on paid Teams or Enterprise plans. MissionCache's statusline is project-aware with OSC 8 deep links into the local dashboard; the native statusline is a generic token/model/git display. Today missioncache wins on persistence, analytics, and the integrated experience. If Agent Teams adds persistent state and a dashboard, that story gets harder - tracked as a known long-term risk.

## When to use something else

MissionCache is not the right answer for every workflow. Use one of these instead if:

- **You want PRD to task decomposition with multi-IDE support, or a loop that runs the tasks for you:** [Taskmaster AI](https://github.com/eyaltoledano/claude-task-master)
- **You want a methodology that enforces TDD and structured planning:** [Superpowers](https://github.com/obra/superpowers) (and you can use it alongside missioncache)
- **You want cross-domain memory that outlives any single project:** [MemPalace](https://www.mempalace.tech/) or [claude-mem](https://github.com/thedotmack/claude-mem)
- **You want a spec-first process with templates you can change:** [Spec Kit](https://github.com/github/spec-kit) (and you can use it alongside missioncache)
- **You want Anthropic's official Kanban and workplace memory with zero setup:** [Productivity Plugin](https://claude.com/plugins/productivity)
- **You want zero-install native multi-session orchestration with no persistent state between runs:** [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) (experimental, ships with Claude Code)
- **You want project state, forks, time tracking and a dashboard in one workbench for a specific project:** MissionCache
