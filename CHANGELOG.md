# Changelog

All notable changes to MissionCache, newest first. Entries dated before the 2026-06 rebrand name the project as it was then (orbit, orbit-db, mcp-orbit).

**Updating:** `uvx --refresh missioncache-install@latest --update` brings everything you have installed current. Your data in `~/.missioncache/` is never touched by an update.

**Writing an entry:** one line per change, 25 words or fewer, saying what changed for the person reading. Mechanism, measurements, and why it was hard belong in the commit message, not here. Affected packages in parentheses at the end.

## Unreleased

## 2026-12-25

- The lead session now passes a change in one project on to others it affects, and tells you what it sent. (plugin, mcp-missioncache, missioncache-db)
- A new project's session gets what the other projects already know about its work, sent by the lead. (plugin, mcp-missioncache, missioncache-db)
- A session says when lead updates wait for it, also when only an earlier session of the project got them. (plugin, mcp-missioncache, missioncache-db)
- A lead that starts within 3 days goes on from the last lead's check, also after `/missioncache:stop-leading`. (plugin, missioncache-db)
- Change notices reach a session also after it was resumed or renamed. (missioncache-db, mcp-missioncache)
- `get_events` takes `contains`, to find changes by a word in the text, the ticket or the project name. (mcp-missioncache, missioncache-db)
- New `get_broadcasts` tool: the lead sees what it already sent, and to which projects. (mcp-missioncache, missioncache-db)
- The change log shows when a project was created, in the dashboard too. (missioncache-dashboard, mcp-missioncache, missioncache-db)
- The VSCode extension is on the VS Marketplace: `code --install-extension missioncache.missioncache`. (missioncache-extension)

Published package versions: missioncache-db 1.0.47, mcp-missioncache 1.0.57, missioncache-dashboard 1.0.40, missioncache-install 1.0.40. Claude Code plugin 1.0.61.

## 2026-12-21

- A lead broadcast counts as delivered to a session only after its send was confirmed. A failed send leaves it waiting in that project's catch-up. (mcp-missioncache, missioncache-db, plugin)
- A Codex uninstall that could not remove the marketplace keeps its files and record and exits with an error, so the next run retries. (missioncache-install)
- When another marketplace named `missioncache` blocks the Codex install, the message says how to remove it. (missioncache-install)

Published package versions: missioncache-db 1.0.46, mcp-missioncache 1.0.56, missioncache-install 1.0.39. Claude Code plugin 1.0.60. missioncache-dashboard is unchanged.

## 2026-12-20.2

- `/missioncache:lead` and `/missioncache:unlead` are now `/missioncache:start-leading` and `/missioncache:stop-leading`, so they no longer look like `/missioncache:load`. (plugin, missioncache-install, missioncache-dashboard)
- In Claude Code, `/missioncache:load` says how many lead broadcasts this project has not seen, and that `/missioncache:catchup` shows them. (mcp-missioncache, plugin)
- A broadcast names the lead session by its title, not `missioncache-lead`. (plugin)
- In Codex the commands are now `$missioncache:load`, `$missioncache:save` and so on, the names Codex shows. Update to pick them up. (missioncache-install)
- The Codex install no longer reports success when another marketplace named `missioncache` is already added. (missioncache-install)
- A Codex uninstall no longer warns when the marketplace is already gone. (missioncache-install)

Published package versions: missioncache-db 1.0.45, mcp-missioncache 1.0.55, missioncache-dashboard 1.0.39, missioncache-install 1.0.38. Claude Code plugin 1.0.59.

## 2026-12-20.1

- A lead designated by an older `missioncache-db` command now shows as the lead in the terminal panels and dashboard after its next prompt. (missioncache-db, plugin)
- `--update` outside a clone moves a clone install to the PyPI release instead of stopping. (missioncache-install)

Published package versions: missioncache-db 1.0.44, mcp-missioncache 1.0.54, missioncache-install 1.0.37. Claude Code plugin 1.0.58. missioncache-dashboard is unchanged.

## 2026-12-20

- Grok Build (Cursor) is supported: the installer adds the MCP server and the `/missioncache-*` commands, as skills, for its desktop and terminal apps. (missioncache-install)
- OpenCode now gets the MissionCache rules, through the `instructions` list in its config. (missioncache-install)
- The lead session keeps its project name. Only a lead with no project is renamed to `missioncache-lead`. (missioncache-db, mcp-missioncache, plugin)
- `/missioncache:load` cuts a long Next Steps list to the first three and the last two, with a count of the rest. (plugin)
- A session no longer stops to ask which peer to notify when the other same-named row is an offline Remote Control session. (plugin)
- `/missioncache:broadcast` sends a lead update to the live sessions it concerns and stores it for later. (missioncache-db, mcp-missioncache, missioncache-install, plugin)
- `/missioncache:catchup` shows a reopened project the broadcasts and fork-family changes it missed. (missioncache-db, mcp-missioncache, missioncache-install, plugin)
- `missioncache-db prune` also deletes lead broadcasts older than 90 days. (missioncache-db)

Published package versions: missioncache-db 1.0.43, mcp-missioncache 1.0.53, missioncache-install 1.0.36. Claude Code plugin 1.0.57. missioncache-dashboard is unchanged.

## 2026-12-06.2

- A slow MissionCache tool call no longer stalls the MCP connection. Tools now run off the event loop, one at a time. (mcp-missioncache)
- `missioncache-install --local` registers the local marketplace before installing, so Claude Code no longer refuses the plugin link in it. (missioncache-install)
- The statusline's Cache cell now comes before Context, so it lines up with the rows around it. A narrow terminal still shows Context first. (missioncache-dashboard)

Published package versions: mcp-missioncache 1.0.52, missioncache-dashboard 1.0.38, missioncache-install 1.0.35. Claude Code plugin 1.0.56. missioncache-db is unchanged.

## 2026-12-06.1

- The statusline's compact warning fits an 80-column terminal, Context and medium Effort get their own colours, and Cache no longer shares Saved's icon. (missioncache-dashboard)

Published package versions: missioncache-dashboard 1.0.37. Claude Code plugin 1.0.55. missioncache-db, mcp-missioncache and missioncache-install are unchanged.

## 2026-12-06

- The statusline context shows how close auto-compact is, like `/context`, with the tokens over the full window, and no longer breaks on a partial payload. (missioncache-dashboard)

Published package versions: missioncache-dashboard 1.0.36. Claude Code plugin 1.0.54. missioncache-db, mcp-missioncache and missioncache-install are unchanged.

## 2026-12-05

- The statusline context percentage counts against the full window again, and the compact warning follows Claude Code's auto-compact window. (missioncache-dashboard)
- missioncache-auto is removed, with the dashboard's Auto view, and `--update` uninstalls it. For autonomous runs, use Claude Code's `/loop` or `/goal`. (missioncache-install, missioncache-dashboard, missioncache-db)
- `/missioncache:prompts` and `/missioncache:mode` are removed. Updating Codex, OpenCode or VSCode also deletes their copies. (plugin, missioncache-install)
- The planning and iteration-log MCP tools are removed. (mcp-missioncache, missioncache-db)
- The Structure tab shows each task's status and dependencies, without the Mode and Prompt columns. (missioncache-dashboard)
- The statusline's Context cell is green while there is room, then yellow and orange as it fills, instead of gray. (missioncache-dashboard)
- A running session no longer reads as closed when the dashboard runs in another time zone or language than the terminal. (missioncache-db, plugin)
- The installer warns when more than one missioncache-statusline is on your PATH, and names the one Claude Code runs. (missioncache-install)
- Opening the dashboard straight on Settings, or reloading there, no longer leaves it stuck behind "Loading dashboard...". (missioncache-dashboard)
- The Windows terminal panels log stays small: it is rotated at startup once past 1 MB and prints each kind of error's traceback once. (missioncache-dashboard)
- The statusline shows the prompt cache: warm until a clock time, or cold with what the next turn re-sends, plus misses and their cause. (missioncache-dashboard)
- A failing statusline source, such as Codex, usage, the latest release or an addon, is retried after a wait of 30 minutes at most. (missioncache-dashboard)
- Codex usage works again after its API began sending no rate limits. (missioncache-dashboard)
- A failed Claude status check never shows OK. An open incident stays on screen for up to 30 minutes. (missioncache-dashboard)
- A subagent's compaction no longer writes a snapshot into your project, or prints the project block into the subagent. (plugin)
- A forked session warns about its parent only when the parent runs in another terminal, and is offered a project when it has none. (plugin)
- After a compaction the lead checks for its running brief loop before offering to start another. (plugin)
- Peer messages, task notices and loop wakeups no longer count as work time or trigger reminders. (plugin)
- Compaction snapshots name the last prompt you typed, not a peer message or task notice. (plugin)
- Time between two heartbeats is no longer lost when they are counted in different batches. (missioncache-db, missioncache-dashboard)
- The Stop hook reminder about updating your files is removed. (plugin)
- The heartbeat hook no longer holds up your prompt. (plugin)
- MCP tool results are sent as compact JSON, so they take less context. (mcp-missioncache)
- The dashboard service writes no access log, and logs a sync only when something changed. (missioncache-dashboard)

Published package versions: missioncache-db 1.0.42, mcp-missioncache 1.0.51, missioncache-dashboard 1.0.35, missioncache-install 1.0.34, missioncache-auto 1.0.10 (final, no longer maintained). Claude Code plugin 1.0.53.

## 2026-12-02.1

- On Windows, `--update` no longer breaks a MissionCache tool that a program is running, such as the MCP server Codex uses. It leaves it and says what to close. (missioncache-install)
- The statusline's usage percentages and reset times line up under each other. (missioncache-dashboard)
- Context replaces Edits in the statusline and shows tokens in use and the window size, like "19% (190K/1M)". `--update` removes the edit-count hook. (missioncache-dashboard, missioncache-install)

Published package versions: missioncache-dashboard 1.0.34, missioncache-install 1.0.33. Claude Code plugin 1.0.52. missioncache-db, mcp-missioncache and missioncache-auto are unchanged.

## 2026-12-02

- After `/missioncache:load` with no name, the session takes the project's name when you pick it, not one prompt later. (plugin, missioncache-db, mcp-missioncache)
- On Windows, a closed session no longer gets notifications or the lead role after another program takes its process id. (missioncache-db, plugin)
- The dashboard now refuses requests from other websites, so a page you visit can no longer change a project. (missioncache-dashboard)
- A new install asks before the statusline uses your Claude sign-in for the Fable weekly limit and extra credits. Existing installs are unchanged. (missioncache-install, missioncache-dashboard)
- A new statusline setting, Model weekly limit and extra credits, turns that fetch on or off. Turning off Claude subscription usage stops it too. (missioncache-dashboard)
- The installer no longer reports a skipped part as installed. The summary lists skipped parts, and parts that need a step, with the reason. (missioncache-install)
- Without the Claude Code CLI the plugin is shown as skipped, and `--update` registers it once Claude Code is there. (missioncache-install)
- A parallel run no longer deletes work an earlier run left in a worktree or on its branch. It stops and names it. (missioncache-auto)
- Saving a dashboard setting no longer writes the other settings' defaults into the file, or replaces a settings file it cannot read. (missioncache-dashboard)
- Uninstalling the statusline leaves a status line command that is not MissionCache's. (missioncache-install)

Published package versions: missioncache-db 1.0.41, mcp-missioncache 1.0.50, missioncache-auto 1.0.9, missioncache-dashboard 1.0.33, missioncache-install 1.0.32. Claude Code plugin 1.0.51.

## 2026-12-01.3

- The install wizard now offers the Windows Terminal panels with a default of yes. Their keyboard shortcuts still default to no. (missioncache-install)
- Without admin rights, the panels install now says Task Scheduler needs them, instead of quoting "Access is denied". (missioncache-install)
- Saved Tabs no longer redraws under the pointer, so a row's buttons stay put while you reach for them. (missioncache-dashboard)

Published package versions: missioncache-dashboard 1.0.32, missioncache-install 1.0.31. Claude Code plugin 1.0.50. missioncache-db, mcp-missioncache and missioncache-auto are unchanged.

## 2026-12-01.2

- The Windows Terminal panels open when their first install ends, and the install says how to pin them to the taskbar. (missioncache-install)
- Stopping the panels or the dashboard on Windows no longer warns about a process that had already ended. (missioncache-install)

Published package versions: missioncache-install 1.0.30. Claude Code plugin 1.0.49. missioncache-db, mcp-missioncache, missioncache-dashboard and missioncache-auto are unchanged.

## 2026-12-01.1

- A resumed session gets its project name back as its title, and keeps its number (`demo-proj-2`) while no other session holds it. (missioncache-db, plugin)
- Updating from outside a clone no longer crashes on panels that were installed from one. They switch to the PyPI release. (missioncache-install)

Published package versions: missioncache-db 1.0.40, mcp-missioncache 1.0.49, missioncache-install 1.0.29. Claude Code plugin 1.0.48. missioncache-dashboard and missioncache-auto are unchanged.

## 2026-12-01

- A save whose Next Steps list leaves out existing steps is refused and writes nothing. Pass `drop_ok: true` to drop them on purpose. (mcp-missioncache, plugin)

Published package versions: mcp-missioncache 1.0.48. Claude Code plugin 1.0.47. missioncache-db, missioncache-dashboard, missioncache-auto and missioncache-install are unchanged.

## 2026-11-30

- A save that adds one step no longer wipes the rest of the project's Next Steps. Use `next_steps_add` to append. (mcp-missioncache, plugin)
- The statusline no longer locks the git index, so your own git commands stop failing with "Unable to create index.lock". (missioncache-dashboard)
- `--iterm-panels` no longer prints how to bind the shortcuts when they are already bound. (missioncache-install)
- Optional Windows Terminal panels list your Claude sessions in a window beside the terminal. Add them with `uvx missioncache-install --wt-panels`. (missioncache-dashboard, missioncache-install)
- Clicking Open twice in the iTerm2 panels no longer risks resuming the same session in two tabs. (missioncache-dashboard)

Published package versions: mcp-missioncache 1.0.47, missioncache-dashboard 1.0.31, missioncache-install 1.0.28. Claude Code plugin 1.0.46. missioncache-db and missioncache-auto are unchanged.

## 2026-10-26

- Optional iTerm2 panels list your Claude sessions in the Toolbelt, with shortcuts between them. Add them with `uvx missioncache-install --iterm-panels`. (missioncache-dashboard, missioncache-install, missioncache-db)

Published package versions: missioncache-db 1.0.39, mcp-missioncache 1.0.46, missioncache-dashboard 1.0.30, missioncache-install 1.0.27. Claude Code plugin 1.0.45. missioncache-auto is unchanged.

## 2026-10-25

- Closed Claude Code sessions are listed with the command that resumes them, in a new Sessions view and `missioncache-db resume`. Project sessions are saved automatically. (missioncache-db, missioncache-dashboard, plugin)

Published package versions: missioncache-db 1.0.38, mcp-missioncache 1.0.45, missioncache-dashboard 1.0.29. Claude Code plugin 1.0.44. missioncache-auto and missioncache-install are unchanged.

## 2026-10-24

- A statusline addon can flag its cell with a red E and make it clickable, by printing `"alert": true` and a `"link"`. (missioncache-dashboard)
- A link cut off at the end of a narrow statusline line no longer leaves the ellipsis clickable. (missioncache-dashboard)

Published package versions: missioncache-dashboard 1.0.28. Claude Code plugin 1.0.43. missioncache-db, mcp-missioncache, missioncache-auto and missioncache-install are unchanged.

## 2026-10-23

- A new release shows in the statusline and the dashboard within an hour, instead of up to six hours later. (missioncache-dashboard)
- The update notice also covers the Claude Code plugin and the MCP server that Codex, OpenCode and VSCode run. (missioncache-dashboard)
- The changelog page opens with how to upgrade, and the statusline update notice links straight to it. (site, missioncache-dashboard)
- A misspelled tool argument now returns an error instead of a success that wrote nothing, which looked like a save lost to a parallel session. (mcp-missioncache)

Published package versions: mcp-missioncache 1.0.44, missioncache-dashboard 1.0.27. Claude Code plugin 1.0.42. missioncache-db, missioncache-auto and missioncache-install are unchanged.

## 2026-10-21

- The reminder to tick finished tasks is one line now, instead of a block listing every unchecked task. (plugin)
- The Lead view shows the newest thing a project waits on and the first of its Next Steps, instead of rows from months ago. (missioncache-db, missioncache-dashboard)
- `/missioncache:load`, `save` and `brief` are a third of their old size, so each run loads less into the session. (plugin)

Published package versions: missioncache-db 1.0.37, mcp-missioncache 1.0.43, missioncache-dashboard 1.0.26, missioncache-install 1.0.26. Claude Code plugin 1.0.41. missioncache-auto is unchanged.

## 2026-10-19

- The dashboard has a Lead view: every project's live session in plain sentences, what waits on you, today's meetings and a live feed. (missioncache-dashboard, missioncache-db)
- In Claude Code, a band above the lead's prompt shows who needs you and links to the Lead view. (plugin)
- Each Claude Code session now reports whether it is working, idle or waiting for you, without a model call. (plugin, mcp-missioncache, missioncache-db)
- `/missioncache:relay <project> <instruction>` sends one instruction from the lead. It runs there only after you pick Run. (plugin, mcp-missioncache, missioncache-db)
- The Lead view's go to tab button brings a session's iTerm2 tab to the front on macOS. (missioncache-dashboard, mcp-missioncache)
- Today's picks stay current: the lead's delta tick rewrites them whenever the order changed. (plugin, missioncache-db)
- Every dashboard page title now sits in the same place, and Refresh moved to the sidebar. (missioncache-dashboard)

Published package versions: missioncache-db 1.0.36, mcp-missioncache 1.0.42, missioncache-dashboard 1.0.25, missioncache-install 1.0.25. Claude Code plugin 1.0.40. missioncache-auto is unchanged.

## 2026-10-09

Published package versions: missioncache-db 1.0.33, mcp-missioncache 1.0.39, missioncache-install 1.0.24. Claude Code plugin 1.0.39. missioncache-auto and missioncache-dashboard are unchanged.

- The lead's `--delta` tick now reports from the change log, with its cursor kept in the database instead of a hand-written snapshot file. (plugin, missioncache-db)
- `get_events` with `after_id` pages from the cursor and reports `has_more`, so a long backlog is never skipped. (mcp-missioncache, missioncache-db)
- `missioncache-db lead mark` stamps that cursor, and `lead show --json` returns it with `is_me`. (missioncache-db)
- Sessions save off-MissionCache actions as a recent change and drafts for you as action items, so the lead's log sees them. (plugin, missioncache-install)
- `/missioncache:fork` and `/missioncache:rename` now rename the session in the same prompt, so peers can reach it under the new name at once. (plugin)
- Renaming a project now points its forks at the new name, so they keep reading its shared context. (missioncache-db, mcp-missioncache, plugin)

## 2026-10-06

Published package versions: missioncache-db 1.0.32, mcp-missioncache 1.0.38. Claude Code plugin 1.0.38. missioncache-auto, missioncache-dashboard and missioncache-install are unchanged.

- MissionCache now keeps a local log of project changes, from sessions and the dashboard. Read it with `missioncache-db events list` or `get_events`. (missioncache-db, mcp-missioncache, plugin)

## 2026-10-05

Published package versions: missioncache-db 1.0.31, mcp-missioncache 1.0.37, missioncache-dashboard 1.0.24, missioncache-install 1.0.23. Claude Code plugin 1.0.37. missioncache-auto is unchanged.

- A fork of a fork now works: reading its parent clears the update dot, the statusline shows the chain, and the dashboard lists it. (plugin, mcp-missioncache, missioncache-dashboard, missioncache-db)

## 2026-10-04.5

Published package versions: missioncache-install 1.0.22. Claude Code plugin 1.0.36. missioncache-db, mcp-missioncache, missioncache-auto and missioncache-dashboard are unchanged.

- `/missioncache:lead-start` and `/missioncache:lead-stop` are now `/missioncache:lead`, its name before 2026-10-04.3, and `/missioncache:unlead`. Shorter names sit higher in the command menu. (plugin)

## 2026-10-04.4

Published package versions: Claude Code plugin 1.0.35. No PyPI package changed.

- `/missioncache:lead-start` renames the session to `missioncache-lead` right away, and `/missioncache:lead-stop` gives the name back, without waiting for another prompt. (plugin)

## 2026-10-04.3

Published package versions: missioncache-install 1.0.21. Claude Code plugin 1.0.34. missioncache-db, mcp-missioncache, missioncache-auto and missioncache-dashboard are unchanged.

- `/missioncache:lead` is now `/missioncache:lead-start`, and the new `/missioncache:lead-stop` ends the role. The old command is gone. (plugin)
- Hooks start with `uv run --quiet --no-project --frozen`, which the Claude plugin directory requires. Nothing changes in how they run. (plugin, missioncache-install)

## 2026-10-04.2

Published package versions: missioncache-db 1.0.30, mcp-missioncache 1.0.36, missioncache-auto 1.0.8, missioncache-install 1.0.20. Claude Code plugin 1.0.33. missioncache-dashboard is unchanged.

- Completing, reopening or renaming a project waits for a write in progress instead of breaking it. (missioncache-db, plugin)
- Completing or reopening a project refuses when the target folder already exists, instead of nesting the project inside it. A late write no longer recreates a moved project's folder. (missioncache-db, plugin)
- `missioncache-install --update` exits 1 when a component fails, like an install does. (missioncache-install)
- A parallel `missioncache-auto` run with no terminal stops with exit 3 and asks for `--yes`, instead of exiting 0 having done nothing. (missioncache-auto)

## 2026-10-04.1

Published package versions: missioncache-db 1.0.29, mcp-missioncache 1.0.35, missioncache-auto 1.0.7, missioncache-install 1.0.19. Claude Code plugin 1.0.32. missioncache-dashboard is unchanged.

- Progress counts ignore checkboxes quoted in prose or code, like a tasks file's format examples. (missioncache-db)
- `tasks_remove` can remove an unnumbered checklist line, such as an old template's `- [ ] Tests pass`. (plugin, mcp-missioncache)
- `missioncache-auto -v minimal <project>` works. The spaced form used to fail. (missioncache-auto)
- `missioncache-auto --effort <level>` sets Claude's effort for every task. (missioncache-auto)
- Sequential runs honor `--timeout`. It used to apply only to parallel runs. (missioncache-auto)
- `/missioncache:fork` splits a parent through `move_to_project` instead of hand edits. (plugin)
- A compaction leaves one line in Recent Changes. The recent turns it saves go to the project's journal instead. (plugin)
- `missioncache-db health` names any section over 15KB, and sections pasted below Recent Changes. `repair --apply` moves those to the journal. (missioncache-db)
- `/missioncache:save` lists stale Waiting-on rows together and drops the ones you pick in one step. (plugin, missioncache-db)
- `bullets_remove` can archive an item to `<name>-archive.md`, and `/missioncache:save` offers it when Gotchas grow too big. (plugin, mcp-missioncache)

## 2026-10-04

Published package versions: mcp-missioncache 1.0.34, missioncache-auto 1.0.6, missioncache-dashboard 1.0.23, missioncache-install 1.0.18. Claude Code plugin 1.0.31. missioncache-db is unchanged.

- `missioncache-auto --sequential --dry-run` shows the plan and stops. It used to start a real run. (missioncache-auto)
- The README explains the lead session and lists every file MissionCache writes and every service it connects to. (docs)
- The landing page is redesigned: the lead session leads, the statusline and all four AI tools are shown, and links get a preview card. (site)
- The docs match the code again: one tool count, Codex skill names, Windows facts, function names instead of line numbers, and a new editor extension page. (docs)
- The landing page scales up on 2K and 4K screens instead of sitting as a narrow column in the middle. (site)
- The README gets to your first project right after Install. Comparisons moved to docs/comparison.md, upgrading to docs/installation.md. (docs)
- Every user guide is rewritten short and plain, about a fifth of its old length. The maintainer detail moved to docs/internals/. (docs)
- The statusline no longer shows an upgrade arrow when you already run the newest version. (missioncache-dashboard)
- `/missioncache:load <project>` and `/missioncache:new <project>` rename the session to the project right away, not one prompt later. (plugin)
- The MissionCache rules Claude loads in every session are about a quarter of their old size. What the MCP tools already say is no longer repeated. (plugin, missioncache-install)

## 2026-09-30

Published package versions: missioncache-db 1.0.28. Claude Code plugin 1.0.30. Everything else is unchanged. The editor extension 0.2.0 is in the repo, not yet on the marketplaces.

- The rules no longer tell Windows sessions to skip peer notifications. Windows has had cross-session messaging since Claude Code 2.1.239. (rules, plugin)
- The rules say which sends report back: a refusal is reported on the same machine, but a send across machines is never confirmed. (rules, plugin)
- The rules use `ListAgents` naming the current session, so a session stops messaging itself, and `notify_when_idle` instead of polling a peer. (rules, plugin)
- The editor extension has a sidebar: open tasks by section, Next Steps and Waiting on, each opening its file at that line. (extension)
- New `missioncache-db extension-project <task_id>` returns one project's tasks, Next Steps and Waiting on, with line numbers, for the sidebar. (missioncache-db)

## 2026-09-23

Plugin-only release: no PyPI packages changed. Claude Code plugin 1.0.27.

- `/missioncache:lead` no longer loops on its own. It asks how often to check and for how long, stopping after 7 hours by default. (plugin, hooks, docs)
- `/missioncache:brief` takes `--until <ISO>`, which ends the lead loop at that time. (plugin)
- The editor extension publishes to Open VSX and the VS Marketplace from one build on an `extension-v*` tag, so Cursor can install it. (ci)

## 2026-09-16

Published package versions: missioncache-db 1.0.27, mcp-missioncache 1.0.33, missioncache-dashboard 1.0.22, missioncache-install 1.0.17. Claude Code plugin 1.0.26. missioncache-auto is unchanged.

- New `/missioncache:brief` reports across all your projects at once: what is urgent, who you are waiting on, and a suggested order around today's calendar. (missioncache-db, mcp-missioncache, missioncache-dashboard, missioncache-install, plugin, docs)
- New `/missioncache:lead` makes one session the manager, and every other session that saves reports its changes to it. Claude Code only. (missioncache-db, plugin, docs)
- New `get_portfolio` tool returns the cross-project rollup the dashboard's Attention view already used, so the two cannot disagree. (mcp-missioncache, missioncache-db)
- New `missioncache-db agenda` reads your calendar from ICS or a command, so the brief can schedule around meetings. (missioncache-db)
- `update_context_file` takes `hub`, which writes the `Hub: [[name]]` line pointing a project at its Obsidian note. (mcp-missioncache, missioncache-db)
- The PreCompact snapshot no longer corrupts the context file it saves. Headings and open code fences in the snapshot could end a section early. (hooks, missioncache-db, mcp-missioncache, plugin, docs)
- An unclosed code fence no longer hides the rest of a context file from every parser. (missioncache-db, mcp-missioncache)
- A section name that appears twice is refused rather than guessed at. (missioncache-db, mcp-missioncache)
- `update_context_file` takes `sections_remove` and `bullets_remove`, and `update_tasks_file` takes `tasks_remove`, which strikes a task through with a reason instead of faking completion. (mcp-missioncache, missioncache-db, plugin, docs)
- `waiting_on_resolve` takes a `kind` of `resolved`, `moved` or `dropped`, so a row that moved is not recorded as answered. (mcp-missioncache)
- New `move_to_project` moves sections, rows and tasks between two projects in one locked operation, so a split cannot half-apply. (mcp-missioncache, missioncache-db, plugin, docs)
- New `missioncache-db repair` fixes context files with duplicate or stranded sections. Dry run by default. (missioncache-db, docs)
- The Windows dashboard survives login again. The hidden-console autostart died on its first print and left an empty log. (missioncache-dashboard)

## 2026-08-25

Published package versions: missioncache-install 1.0.16, mcp-missioncache 1.0.30. Claude Code plugin 1.0.24. missioncache-db, missioncache-auto and missioncache-dashboard are unchanged.

- `create_missioncache_files` accepts lists and nested dicts in the plan sections instead of crashing. (mcp-missioncache)
- Updating on Windows no longer risks a half-deleted dashboard install. Running processes are stopped first, and the upgrade is refused if they survive. (missioncache-install)

## 2026-08-24

Published package versions: missioncache-dashboard 1.0.21. Claude Code plugin 1.0.23. Everything else is unchanged since 2026-08-23.

- The per-model usage counter renders on Windows and Linux. The token reader only checked an env var, never the credentials file. (missioncache-dashboard)

## 2026-08-23

Published package versions: missioncache-db 1.0.24, missioncache-dashboard 1.0.20. Claude Code plugin 1.0.22. mcp-missioncache, missioncache-auto and missioncache-install are unchanged.

- Windows renders the statusline instead of a blank block. A piped stdout defaulted to cp1252, which cannot encode the emoji every line carries. (missioncache-dashboard, plugin)
- New `missioncache-db extension-state` returns a JSON snapshot of every active project. It is the data layer for the editor extension now in the repo. (missioncache-db)

## 2026-08-19.7

Published package versions: missioncache-install 1.0.15. Claude Code plugin 1.0.21. Everything else is unchanged since 2026-08-19.6.

- Codex gets all eight workflows as native skills, invoked as `$missioncache-<name>`, replacing the commands Codex could not load. (missioncache-install)

## 2026-08-19.6

Published package versions: missioncache-db 1.0.23, mcp-missioncache 1.0.29. Claude Code plugin 1.0.20. missioncache-auto, missioncache-dashboard and missioncache-install are unchanged.

- The seven planning tools work for the first time. Every one crashed on first call: they were written against a database interface that lived on another class. (missioncache-db, mcp-missioncache)

## 2026-08-19.5

Published package versions: missioncache-install 1.0.14. Everything else is unchanged since 2026-08-19.4.

- `--update` upgrades the MCP server for Codex, OpenCode and VSCode instead of skipping it whenever it was already on PATH. (missioncache-install)

## 2026-08-19.4

Published package versions: mcp-missioncache 1.0.28, missioncache-dashboard 1.0.19. Claude Code plugin 1.0.19, which is what carries the 1.0.27 MCP fixes to Claude Code for the first time. missioncache-db 1.0.22, missioncache-auto 1.0.5 and missioncache-install 1.0.13 are unchanged.

- Claude Code gets the previous release's MCP fixes. It runs the server from the plugin, so a plugin bump is required even when only packages changed. (plugin, docs)
- Every MCP client now receives the behavioural rules, not only Claude Code, through the server instructions field. (mcp-missioncache)
- The Structure panel reports the gap when its header count and its table disagree, instead of quietly rendering fewer rows. (missioncache-dashboard)

## 2026-08-19.3

Published package versions: missioncache-install 1.0.13. Everything else is unchanged since 2026-08-19.2.

- `uvx missioncache-install --update` installs the update. It resolved from a cached index and reinstalled the version you already had, reporting every component green. (missioncache-install)

## 2026-08-19.2

Published package versions: mcp-missioncache 1.0.27, missioncache-dashboard 1.0.18, missioncache-auto 1.0.5. Claude Code plugin 1.0.18, missioncache-db 1.0.22 and missioncache-install 1.0.12 are unchanged.

- Completing a task in missioncache-auto no longer ticks its subtasks along with it. (missioncache-auto)
- The project page's Tasks tab is readable. A completed item's shipping narrative collapses behind a dated disclosure. (missioncache-dashboard)
- The Tasks tab states done, open and percent, and the Plan tab says plainly when a project never wrote one. (missioncache-dashboard)
- Adding a task no longer corrupts the file it is added to. New tasks go into a dated `## Additions` section at the end. (mcp-missioncache)

## 2026-08-19.1

Published package versions: missioncache-install 1.0.12. Claude Code plugin 1.0.18 and the other four packages are unchanged since 2026-08-19.

- The missioncache-install test suite no longer rewrites your own install state, which broke the next update from outside the clone. (missioncache-install)

## 2026-08-19

Published package versions: missioncache-dashboard 1.0.17, missioncache-install 1.0.11. Claude Code plugin 1.0.18. (missioncache-db 1.0.22, mcp-missioncache 1.0.26 and missioncache-auto 1.0.4 are unchanged this cycle and keep their versions.)

- `/missioncache-fork` and `/missioncache-rename` ship to Codex, OpenCode and VSCode, with the Claude-only session steps stripped rather than shipped. (missioncache-install, plugin)
- Checkboxes in the Tasks tab sit beside their task text instead of above it behind a stray bullet. (missioncache-dashboard)
- The task-numbering reference moved out of the Tasks tab's reading flow into a `?` button in the corner. (missioncache-dashboard)
- An absent `ListAgents` row is no longer read as proof a peer is gone, since the list can be too long to check. (rules, plugin)
- The landing page gained a feature card for parallel sessions. (site)
- The landing page's Windows FAQ and MCP tool count had been stale for three weeks. (site)
- Corrected a claim in three places that native Windows had no real-hardware CI. That job landed on 2026-08-15. (docs)

## 2026-08-17.1

Published package versions: missioncache-db 1.0.22, mcp-missioncache 1.0.26, missioncache-auto 1.0.4, missioncache-dashboard 1.0.16. Claude Code plugin 1.0.16. (missioncache-install is unchanged since 2026-08-17 and stays at 1.0.10.)

- A relative `MISSIONCACHE_ROOT` is refused rather than resolved. The consumers do not share a working directory, so it names a different place in each. (missioncache-db)
- `MISSIONCACHE_ROOT` moves every data path, not only some. An empty value no longer falls back to the working directory. (missioncache-db, mcp-missioncache, missioncache-dashboard, plugin)
- `installation.md` covers native Windows and WSL2 in a section of its own, starting with the fact that the two are separate installs. (docs)

## 2026-08-17

Published package versions: missioncache-db 1.0.20, mcp-missioncache 1.0.25, missioncache-auto 1.0.3, missioncache-dashboard 1.0.15, missioncache-install 1.0.10. Claude Code plugin 1.0.15.

### Native Windows

**Requires Claude Code 2.1.139 or newer**, where hook `args` (exec form) was added. An older client drops `args` and runs bare `uv`, which exits non-zero.

- Plugin hooks run on native Windows, with no WSL. hooks.json moved to the exec form, and each hook makes the bundled database importable itself. (plugin, missioncache-install, docs)
- The slash commands stop assuming `python3` exists, probe-running each candidate instead of trusting PATH. (plugin)
- The dashboard registers for autostart: a Task Scheduler task, falling back to a Run-key entry when schtasks refuses without elevation. (missioncache-dashboard)
- missioncache-auto runs Claude portably. `.cmd` shims resolve, and the process tree is reaped with `taskkill`. (missioncache-auto)
- Bare-name executable resolution is centralised, and refuses a result found in the current directory. (missioncache-install, missioncache-dashboard, missioncache-auto)
- The installer copies where Windows refuses symlinks, and writes the statusline path quoted. (missioncache-install, missioncache-dashboard)
- A bundle exported on macOS or Linux imports on native Windows. Export from Windows stays out of scope. (missioncache-db, docs)

### Cross-session notifications

- Every MCP tool that rewrites a project's files returns `live_sessions`, not only `update_context_file`. (mcp-missioncache, rules)
- The send protocol tries the bare `ListAgents` name first and falls back to the ref the rejection itself prints. (rules)
- Session titles recompute on every prompt, so a session left holding a `-2` suffix drops back to the plain name. (plugin)
- The SessionStart hook takes its session identity from stdin rather than the environment, which a child session inherits. (plugin, docs)
- New `missioncache-db prune-sessions` deletes the per-session state of sessions that are gone. One machine held 2,318 pid records. (missioncache-db, docs)
- A notify target with no `ListAgents` row is skipped with a one-line note instead of blocking on a question. (rules)

## 2026-08-13

Published package versions: missioncache-db 1.0.19, mcp-missioncache 1.0.24, missioncache-dashboard 1.0.14, missioncache-install 1.0.9. Claude Code plugin 1.0.13.

### Cross-session notifications

- A session writing into another project's context now tells that project's live sessions, instead of leaving them on what they read at load time. (mcp-missioncache, rules)
- New `session_title` hook names each session after its project, so a peer can be addressed at all. (plugin)
- New helpers `live_sessions_for_project`, `bound_project_for_session` and `session_is_alive`. (missioncache-db)
- `update_context_file` excludes the calling session from `live_sessions`. One `claude` process hosts many sessions at once. (missioncache-db, mcp-missioncache)
- A session is listed as live only when its pid proves it, not merely when it is not proven dead. (missioncache-db)
- The send protocol documents that a send is not a delivery: a held message still returns success to the sender. (rules)
- A cross-session peer is addressed by its `ListAgents` name and the row's `[ref]`, which is per-listing. (rules)

### Statusline

- The usage line shows a per-model weekly counter, read from the `limits` array where the number actually appears. (missioncache-dashboard)

### Context files

- `imported_event` constrains its `heading` and `related_project`, both of which are interpolated into markdown the digest parses. (mcp-missioncache)
- Repeating an `imported_event` whose heading exists is a no-op instead of stacking a duplicate section. (mcp-missioncache)
- A failed hooks-state read logs a warning instead of returning "no peers" indistinguishably from success. (missioncache-db)
- The `session_title` hook no longer raises on stdin carrying valid JSON that is not an object. (plugin)
- `live_sessions_for_project` returns `last_active` rather than `bound_at`. (missioncache-db)
- `update_context_file` gained `imported_event`, which writes the cross-project event section under the lock. (mcp-missioncache)

## 2026-07-30

Published package versions: mcp-missioncache 1.0.20, missioncache-dashboard 1.0.13, missioncache-install 1.0.8. Claude Code plugin 1.0.9.

- Every third-party dependency caps its major version, after an upstream 2.0.0 reached users with no release on our side. (mcp-missioncache, missioncache-dashboard, missioncache-install)
- The MCP server migrated to mcp SDK 2.0. (mcp-missioncache)
- A project deleted outside the dashboard no longer lingers as a ghost row. The mirror sync reconciles deletions now. (missioncache-dashboard)
- The demo seeder mirrors action items into the context files, so the demo matches a real project. (missioncache-dashboard)

## 2026-07-29.1

Published package versions: mcp-missioncache 1.0.19. Claude Code plugin 1.0.8.

- The MCP server crashed on startup in freshly resolved environments. `mcp` 2.0.0 removed the module we imported, and our spec had no upper bound. (mcp-missioncache, plugin)
- Random characters after a terminal resize were root-caused to Claude Code itself. What was ours: rows no longer pad to full width. (missioncache-dashboard)
- Column padding is no longer emitted after a row's last cell, where it aligned nothing and could force a spurious ellipsis. (missioncache-dashboard)
- Statusline addon output is stripped of C1 control characters as well as C0. (missioncache-dashboard)
- A statusline crash holds its height instead of silently removing the whole statusline area. (missioncache-dashboard)
- The action-items badge is a real icon, and its tooltip says open action items rather than just a number. (missioncache-dashboard)

## 2026-07-29

Published package versions: missioncache-install 1.0.7, missioncache-dashboard 1.0.12.

- The update-available notice clears after the update that fixes it. Nothing invalidated the shared cache, so it persisted for hours. (missioncache-install, missioncache-dashboard)
- An editable install no longer nags forever. Its metadata version is frozen at install time and is excluded from the verdict. (missioncache-install, missioncache-dashboard)
- `--update` refreshes the Claude Code plugin, which it never did, so users stayed on the plugin version they first installed. (missioncache-install)
- A component that failed during install is recorded and retried on every `--update`. (missioncache-install)
- `--update` on a machine with a reset state file reports installed-but-untracked components instead of saying there is nothing to do. (missioncache-install)
- A `statusLine` you have since pointed elsewhere is left alone during an update. (missioncache-install)
- A second install run no longer replaces the backup the first run made. (missioncache-install)
- A rules file without the managed marker is yours and is never touched on install. (missioncache-install)

## 2026-07-28

Published package versions: missioncache-db 1.0.15, mcp-missioncache 1.0.18, missioncache-dashboard 1.0.11. Claude Code plugin 1.0.7.

- New project-management layer: action items, stakeholders, tickets and due dates, mirrored into read-only context-file sections. (missioncache-db, mcp-missioncache, missioncache-dashboard, plugin)
- New `action-item`, `stakeholder`, `ticket` and `due-date` CLI groups, and `health` flags overdue items and near due dates. (missioncache-db)
- Six new PM tools, and `get_context_digest` carries the due date and open action items. (mcp-missioncache)
- `/missioncache:load` renders action items above Waiting on, and `/missioncache:save` proposes completions and captures new commitments. (plugin)
- The dashboard opens on a new Attention view: what needs you today, who you are waiting on, and which projects are outstanding. (missioncache-dashboard)
- Colour on the Attention view carries one meaning each. Red is you are late, amber is someone else's latency. (missioncache-dashboard)
- The Attention view reported zero overdue on days you were the blocker. A Waiting-on row naming you counts now. (missioncache-dashboard)
- Project groups sort on a total order, so the same day's list cannot come back in a different order. (missioncache-dashboard)
- `/api/today` splits by who owes the work rather than by which table stored it. (missioncache-dashboard)
- Tickets are system-agnostic: a label and a URL is the whole interface. A legacy `jira_key` migrates on the first PM write. (missioncache-db)
- Bundles carry the PM layer, and older bundles without it import unchanged. (missioncache-db)
- The Attention view uses the app's own design tokens instead of a palette of its own. (missioncache-dashboard)
- Page headings are readable in light mode. The gradient built for the dark surface measured 1.44:1 against white. (missioncache-dashboard)
- The demo seeder produces the Attention view: PM data, real git history per repo, and a category per project. (missioncache-dashboard)
- Re-seeding starts each repository from scratch, so the second run no longer reports commits that are empty. (missioncache-dashboard)

## 2026-07-21

Plugin-only release: no PyPI packages changed. Claude Code plugin 1.0.6.

- The statusline's task counter no longer sits stale between explicit saves. Its reminder now fires on a signal real projects use. (plugin)

## 2026-07-19.3

Published package versions: missioncache-dashboard 1.0.10.

- Updating no longer stops to ask about its own port. The probe recognises the machine's own dashboard and continues. (missioncache-dashboard)

## 2026-07-19.2

Published package versions: missioncache-db 1.0.14, mcp-missioncache 1.0.17, missioncache-dashboard 1.0.9.

- Complete and reopen a project from the dashboard, with the same file moves the MCP tool performs. (missioncache-db, mcp-missioncache, missioncache-dashboard)
- The statusline's Saved cell has its own colour and sits next to Project, instead of looking identical to Last Action. (missioncache-dashboard)
- The dashboard starts on a clean machine. A missing dependency, a missing directory, and a swallowed traceback that hid both. (missioncache-dashboard)
- New CI smoke test installs from the tree on a clean runner and asserts the dashboard actually serves. (missioncache-install)

## 2026-07-19.1

Published package versions: missioncache-dashboard 1.0.8.

- You now learn when a release is out, in the dashboard, the statusline and `/missioncache:load`. Nothing watched PyPI before. (missioncache-dashboard, plugin)
- The Project row gained a Saved cell: when the project's own context file last changed, always with a date. (missioncache-dashboard)

## 2026-07-19

Published package versions: missioncache-db 1.0.13, mcp-missioncache 1.0.16, missioncache-install 1.0.6, missioncache-dashboard 1.0.7.

- The dashboard service installs on systemd-less Linux, falling back to a profile autostart instead of crashing. (missioncache-dashboard)
- The Codex install works end to end: a rejected manifest key, a stanza that never populated the cache, and per-call approvals. (missioncache-install, plugin)
- Non-Claude commands can no longer touch Claude's session state. A Codex run had hijacked a live Claude session's binding. (missioncache-install, plugin)
- A session's explicit project binding is no longer vetoed by cwd, which silently broke forks and cross-repo work. (missioncache-db, mcp-missioncache, plugin)
- The binding file records the task id, so it survives a rename and cannot route into a reused project name. (missioncache-db)
- The PreCompact snapshot never fired: it looked for the project files in the wrong place. No snapshot had landed since the redesign. (plugin)
- The PreCompact hook leaves a breadcrumb when it cannot find the project, instead of bailing quietly. (plugin)
- The docs stop overpromising Windows support. (docs, site)
- The fork staleness indicator says who and when, and clears as soon as you read the parent. (missioncache-dashboard, mcp-missioncache)
- The landing page leads with the problem rather than the machinery. (site)
- Fork families render as a tree in the projects table, with the parent keeping its own row. (missioncache-dashboard)
- The website describes forks as project forks with shared memory, not conversation forks or git forks. (site, docs)
- The dashboard sidebar links to the website and the changelog, and shows the running version. (missioncache-dashboard)
- The dashboard's OpenAPI metadata reports the real package version instead of a hardcoded one. (missioncache-dashboard)
- New `docs/forks.md`, including the part that was missing: when two separate projects is the better answer. (docs)
- The landing page opens in dark theme and explains how to get uvx. (site)
- Links on the landing page are underlined at rest and have focus rings. (site)

## 2026-07-14

Published package versions: missioncache-db 1.0.12, mcp-missioncache 1.0.14, missioncache-dashboard 1.0.6.

- A project can be created as a fork of a parent, sharing the parent's context while keeping its own tasks. (missioncache-db, mcp-missioncache, missioncache-dashboard, plugin)
- The `**Fork of:**` header is the source of truth. The scan re-heals a lost link and refuses ambiguous matches. (missioncache-db)
- Parallel sessions on a fork see when a sibling updated the shared layer. (mcp-missioncache, missioncache-dashboard)
- Completing a parent with active forks warns, and its context stays readable from `completed/`. (missioncache-db)
- Every dashboard screen opens with the same title-and-description header. (missioncache-dashboard)
- The Structure tab links into the Auto page with that project's graph already selected. (missioncache-dashboard)
- New `addons_after_status` setting places statusline addon rows below the Claude status line. (missioncache-dashboard)

## 2026-07-13

Published package versions: missioncache-db 1.0.11, missioncache-dashboard 1.0.5.

- The statusline can carry your own cells. An addon names a command, and its output renders as a cell. (missioncache-dashboard)
- Addons fail closed. A command that breaks, times out or is slow renders a blank cell instead of taking down the statusline. (missioncache-dashboard)
- Delete, export and import projects from the dashboard instead of only from the CLI. (missioncache-dashboard, missioncache-db)
- Export streams a bundle of the markdown tree. The database itself never travels. (missioncache-db)
- The dashboard ships a favicon and a web app manifest, so it installs as a standalone app. (missioncache-dashboard)

## 2026-07-11.1

Published package versions: missioncache-dashboard 1.0.4, missioncache-install 1.0.5.

- The dashboard pins its markdown renderer with an integrity hash, so a compromised CDN cannot swap it. (missioncache-dashboard)
- missioncache-install ships a rebuildable sdist. (missioncache-install)

## 2026-07-11

Published package versions: missioncache-db 1.0.10, mcp-missioncache 1.0.13, missioncache-auto 1.0.2, missioncache-dashboard 1.0.3, missioncache-install 1.0.4.

- Parallel missioncache-auto runs give each worker its own git worktree and branch by default. (missioncache-auto)
- Three pre-run refusals prevent lost work when the worktree and auto-commit settings conflict. (missioncache-auto)
- A dirty worktree is left on disk with its branch and a warning, instead of being force-removed. (missioncache-auto)
- Auto-commit detects untracked-only output, and never commits `.env*` at any depth. (missioncache-auto)
- The statusline's context percent matches Claude Code's own number, and `NO_COLOR` is honoured. (missioncache-dashboard)
- Installer config writes are atomic and leave one `.bak` per run. (missioncache-install)
- Dashboard hardening: remaining unescaped values, error and freshness states, and keyboard access. (missioncache-dashboard)
- Timestamps use the local timezone instead of a hardcoded `Asia/Jerusalem`. (missioncache-dashboard)
- `process_heartbeats` rolls back on failure. (missioncache-db)
- Dropped the hardcoded legacy-path migration from the cleanup command. (plugin)
- The Stop hook detects edited project files correctly before reminding you to save. (plugin)
- New `## Waiting on` section, maintained by `waiting_on_add` and `waiting_on_resolve` and shown beside Next Steps on resume. (missioncache-db, mcp-missioncache)
- Recent Changes keeps its newest 12 entries. Older ones roll into `<name>-journal.md`. (missioncache-db, mcp-missioncache)
- New `get_context_digest` tool, so `/missioncache:load` reads a digest instead of the whole context file. (mcp-missioncache)
- New `missioncache-db health`: stale saves, stale waiting-on rows, oversized context files and missing sections. (missioncache-db)
- The new-project template follows the canonical section order. (missioncache-db, plugin)
- One-time migration script brings existing context files onto the conventions. (missioncache-db)
- Section-heading matches are anchored to line start. A bullet mentioning `## Recent Changes` had become the insertion anchor. (mcp-missioncache, plugin)
- Every structure scan is fence-aware, so a heading inside a code sample cannot shadow the real section. (missioncache-db, mcp-missioncache)
- Waiting-on cell values are pipe-escaped, so a literal `|` no longer shifts every column on the next rewrite. (missioncache-db)
- The server's dependency floor moved to the missioncache-db version carrying the module it imports at load. (mcp-missioncache)
- Custom categories: a name, an emoji and a colour, managed from Settings and accepted everywhere the built-ins are. (missioncache-db, mcp-missioncache, missioncache-dashboard)
- Deleting a custom category always succeeds. Projects still carrying it keep the value. (missioncache-dashboard)
- Dashboard CORS is scoped to its own origin, and the credentials flag is gone. (missioncache-dashboard)
- Categories are editable after creation, from the dashboard and from the new `update_task` tool. (missioncache-db, mcp-missioncache, missioncache-dashboard)
- Task updates reach the dashboard's read path again on DuckDB files created by the migrate script. (missioncache-dashboard)
- `jira_key` is escaped in the task lists, in element bodies and in attributes. (missioncache-dashboard)
- `migrate_to_duckdb.py` no longer crashes on databases without the lazily-created feature tables. (missioncache-dashboard)
- New projects filter bar: search, category chips and a repo dropdown, across both tables at once. (missioncache-dashboard)
- New `docs/cli.md` for the deliberately CLI-only operations, with the MCP server pointing every client at it. (mcp-missioncache)
- New project category taxonomy, assigned at creation instead of guessed from the project name. (missioncache-db, mcp-missioncache, missioncache-dashboard)
- The statusline can hide model-suspension notices, which never resolve and otherwise pin for weeks. (missioncache-dashboard)
- The statusline's Last Action moved to the top row. (missioncache-dashboard)
- Removed the statusline's `Task:` field. (missioncache-dashboard)
- `__version__` derives from installed metadata, so it cannot drift from the published version. (missioncache-install, mcp-missioncache, missioncache-auto, missioncache-dashboard)
- The installer banner no longer wraps mid-word on terminals narrower than 80 columns. (missioncache-install)
- Removed the `pending-task.json` legacy state file and its writers. Leftover files are harmless and can be deleted by hand. (orbit-db, mcp-orbit, plugin)
- `get_task` accepts `session_id` and binds the session atomically, so a skipped bash step cannot leave the statusline stale. (mcp-orbit, plugin)
- The statusline no longer shows a stale project after resuming at a parent directory holding several repos. (plugin)
