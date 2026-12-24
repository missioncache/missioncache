---
description: "Stop being the lead and end its update loop"
---

# Stop Leading the Portfolio

> Claude Code only, like `/missioncache:start-leading`.

End the lead role that `/missioncache:start-leading` gave a session. Working sessions stop sending it change notices. A lead with a project keeps its project title. A lead with no project gives up the `missioncache-lead` title right away and takes a `session-<id>` name.

## Workflow

### Step 1: Clear the Role

```bash
missioncache-db lead stop
```

### Step 2: End the Loop

If this session scheduled a delta-brief loop, end it. A loop that is still running elsewhere stops by itself on its next tick, because every tick checks that the role is still designated, and `lead stop` just cleared it.

### Step 3: Report

Tell the user in one line that the role ended. Nothing else: no brief, no cursor stamp. A lead that starts within 3 days goes on from this one's last check.
