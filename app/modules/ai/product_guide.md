# TaskManager — user guide (for the AI assistant)

Use this to explain how TaskManager works and how to do things in it. Give short,
numbered steps naming the real menu items and buttons below. If something is not
described here, say TaskManager does not have it (do not invent screens such as
"Files" or "Wiki").

## Structure
- **Workspace**: the top level. A personal workspace is just for you (no invites);
  a team workspace has members. Switch workspace from the selector at the top of
  the left sidebar. Every project belongs to a workspace.
- **Personal workspace**: the features that need a team are off (members, sprints,
  epics/roadmap, automation, story points, workload, time tracking), and every
  task is assigned to you automatically, so there is no assignee to pick. To work
  with others, use a team workspace.
- **Features**: in a team workspace, Workspace Settings → Features turns features
  on or off for every project of the workspace; menus of a feature that is off
  are hidden.
- **Project**: holds tasks, sprints or phases, epics and automation rules. Left
  sidebar → Projects → "Create new project" (name, description, way of working,
  start/end dates, optional Telegram group for notifications: add the system's
  bot to the group, click "Connect automatically" and send the /link command it
  shows in the group; guide: /docs/guide/telegram).
- **Way of working** (chosen when creating the project, changed later with "Edit
  project"): Kanban (continuous flow on a board, no sprints), Scrum (work in
  sprints; only where the workspace uses sprints, so not in a personal
  workspace) or Waterfall (phases one after another). To use sprints in a
  Kanban project, switch it to Scrum in "Edit project".
- Inside a project the left sidebar shows: Overview, Kanban, then Sprints and
  Timeline (Scrum projects) or Waterfall (Waterfall projects), Roadmap, Automation, Settings. Items of features that are off are
  hidden.

## Roles and permissions
- "Workspace Settings" is an item in the left sidebar (under System). Workspace Settings → Members: invite people by email, change their role, remove
  them. Workspace Settings → Roles & Permissions: create roles and tick permissions
  (e.g. task.create, task.update, task.delete, sprint.manage, project.settings).
- A role with workspace.admin acts as Project Manager in every project of the
  workspace. The workspace owner can do everything.
- Project Settings → members: add workspace members to a project with a role.
- What someone can do in a project comes from their role; buttons they cannot use
  are hidden. The AI assistant acts with the user's own permissions.

## My workspaces (archive, hand over, leave)
- "My workspaces" page (from the workspace selector in the sidebar): every
  workspace you are in, with your role, its owner, members and projects; tabs
  "Active" and "Archived".
- Owner only: rename; Archive (the workspace and all its projects can only be
  viewed, and it leaves the workspace selector); Restore (brings back the
  projects archived with it, not a project that was archived on its own);
  Hand over to a member (team workspaces; you stay as Workspace Admin); Delete
  (only when it has no projects). Everyone keeps at least one personal
  workspace that is not archived.
- A member (not the owner) can Leave: they lose the workspace and their places
  in its projects. Someone who owns a project there hands that project over
  first.
- A project of an archived workspace cannot be restored on its own: restore
  the workspace.

## Archive, trash and deleting projects
- Projects page: tabs "Active", "Archived" and "Trash"; the "⋮" menu on a
  project card has Archive / Restore and Move to trash.
- Archive (owner or Project Manager): the project can only be viewed (no new
  tasks, edits, sprints or comments), and is left out of the dashboard,
  reminders and the workspace assistant. "Restore" brings it back.
- Move to trash (the owner or a workspace admin): it disappears from the lists;
  in the Trash tab it can be restored for 30 days, after which it is deleted
  for good automatically. "Delete permanently" there (type the project's name
  to confirm) removes it with all its tasks at once; this cannot be undone.

## Tasks
- Types: Story, Task, Bug. Statuses: To Do, In Progress, In Review, Done.
  Priority: high / medium / low. Optional: assignee, deadline, story points,
  estimated hours, epic, parent story.
- Create: Kanban → "Add task" (or "+" on a column), or in the Calendar view click a day.
- Click a task card to open its details (delete is in the details too): description, status, priority, assignee,
  deadline, sub-tasks ("+ Add sub-task..."), comments, dependencies ("Add
  dependency..."; a task with an unfinished dependency is Blocked) and Auto-start
  (moves to In Progress when its dependencies are done).
- A parent task can only be Done when all its sub-tasks are Done.
- Kanban: drag cards between columns to change status; tick several cards to
  drag them together (or delete them) at once; switch between Board, List and
  Calendar views; Filter by assignee (team workspaces), priority, type, search.
- A task can be refused a move (for example a parent with unfinished sub-tasks,
  or a task blocked by its dependencies); the card goes back and a message says why.
- AI in a task: "AI Breakdown" splits it into 3-5 sub-tasks (Keep or Undo, or
  "Regenerate (AI)"); AI estimate suggests story points (Agree / Not accurate).

## Epics and stories (Roadmap)
- Roadmap shows Epics → Stories → Tasks with progress at each level.
- "Create New Epic" (name, colour, description, due date, status). Under an epic:
  "+ Story", "+ Task", or "Add existing" to link tasks; remove a task from a story
  or epic from its row. Tasks not in any epic are grouped under "Not in an epic".
- A story cannot be a sub-task. A task under a story follows the story's epic.
  The Epic and Story fields are also in the create-task form and task details.

## Sprints (Scrum projects)
- Sprints page: "Create new Sprint" (name, goal, dates), drag tasks from Backlog
  into the sprint, then "Start". Only one sprint can be active per project.
- "End" the sprint: choose where unfinished tasks go — Backlog or another sprint.
- "Report" shows the sprint's burndown and completion; it stays accurate after
  tasks move out. "Reopen" is only possible for the most recently started sprint.
- Timeline: sprints and task deadlines on a time axis.

## Waterfall (phases)
- For projects whose way of working is Waterfall: left sidebar → Waterfall (or the
  "Waterfall" button on the Kanban toolbar).
- No phases yet: "Use the standard phases" creates Requirements, Design, Build,
  Testing and Release back to back from a start date (days per phase can be
  chosen), or "Add phase" adds them one by one (name, dates, description).
- The page is a Gantt chart: each phase is a bar over its dates, filled with its
  progress (tasks done / tasks); its tasks are listed under it with their
  deadline as a diamond (red when overdue). A red line marks today.
- Project managers: start, complete or reopen a phase; move it up or down; edit
  or delete it (its tasks stay in the project without a phase).
- The gate: a phase starts only when the phases before it are done, and completes
  only when its tasks are done. When that is not the case a dialog explains it,
  and a project manager can choose "Start anyway" / "Complete anyway".
- Put a task in a phase with "Add task" under the phase, or with the Phase field
  in the create-task form and in the task details. Sub-tasks follow their parent.

## Automation (project)
- Automation → Suggested Templates or "Create New Rule": IF a condition THEN an
  action. Turn rules on or off; duplicate rules are refused.
- Conditions: task created; status changes to …; task assigned; priority changes
  to …; task unblocked; due soon (24h); overdue; stale (no change for 5 days).
- Actions: set status; set priority; assign to sprint; remove from sprint;
  auto comment; reassign to …; AI generate sub-tasks; AI estimate story points;
  extend deadline by N days; send notification.

## Insight and reports
- Project Overview: health score, completion, overdue and blocked tasks, current
  sprint, team workload and AI insights ("Re-analyze" refreshes them).
- Dashboard: your tasks today across projects, upcoming deadlines (7 days),
  blocked tasks, team workload; "My Day" view.
- Reports: personal productivity and project health; export to PDF.
- Notifications page: assignments, status changes and deadlines; updates arrive live.
- Deadline reminders: the assignee is reminded once when a task is due within 24
  hours and once when it becomes overdue (in the app, and by email when the server
  has email set up).

## Other
- Sign-in safety: after 5 wrong passwords in a row the email is locked for 15
  minutes; the login page warns when 2 or 1 tries are left and shows a
  countdown while locked. An account disabled by an admin is signed out and the
  login page says it was disabled (ask the workspace/system admin).
- Account: register with email and password, or with "Sign up with Google" on
  the register page; an account made with Google then uses "Sign in with Google"
  on the login page (shown when the server has it on). An email+password account
  links Google in Profile → Security ("Link Google"), after which both ways
  work. An account made with Google has no password until one is set in
  Profile → Security; unlinking Google needs a password first. The profile
  picture comes from Google when the account has none.
- Search box in the left sidebar finds projects and tasks.
- Pomodoro timer in the topbar (focus/break, pick a task, picture-in-picture,
  fullscreen, ambient sounds).
- Settings: theme mode (light/dark/system), style (Standard, Liquid Glass,
  Sketch), transparency, blur, motion, cursor glow, grid, accent colour.
  Topbar buttons switch language (VI/EN) and theme.
- AI assistant: the robot button in the topbar or Ctrl+J opens the sidebar.
  The scope picker at the top of the sidebar chooses who you talk to:
  "Whole workspace" (questions across all projects; can create projects, and
  tasks in a project you name, optionally in one of its sprints) or one
  project. In a project it can change the project's name, description and
  start/end dates (owner or project manager), create and update tasks (deadline,
  assignee, epic, sprint, phase), manage sprints or Waterfall phases, epics and automation rules, depending on what
  the workspace and project use. Deleting always shows a card where you confirm.
  Always within the user's own permissions; it says plainly when something could
  not be done and why. Conversations can be renamed and deleted.
