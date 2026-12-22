# Changelog

## 1.13.1 (2026-12-22)

- Calendar: a role part run with `tasks_from:` now also runs the task files
  it includes (`include_tasks`, `import_tasks`, at any depth) and the roles
  they call. A timer set in such a file was listed as
  `schedule_no_playbook` although a playbook gives it to its host. A
  `when:` on the include is not read.

## 1.13.0 (2026-12-15)

- **Calendar** view: what runs by itself and when. Cairn IaC finds the
  systemd timers (`OnCalendar=`, `OnUnitActiveSec=`) and cron jobs of the
  roles and playbooks, fills `{{ var }}` from the role defaults and
  `group_vars/all`, `{{ item }}` from the task's `loop:`, reads a simple
  `when:` per host, and places each on the hosts of the plays that run it.
  A new `schedules_file` (YAML, in the repository) adds what is set
  elsewhere (a Proxmox backup job, a CI cron, the distribution's timers as
  a hidden "system" layer) and facts about the others (`target`,
  `duration`, `category`).
- Times are converted from each host's clock zone (`timezones`, by host or
  group) to `display_timezone`, summer time included, over the next 7
  days: a 24 h band per host for daily runs, the week for the others, a
  list for what runs every hour or more often, and every schedule with its
  rule, file and line.
- **Overlaps**: a run that starts while another one with a known
  `duration` runs on the same host or the same `target`.
- `live_schedules_file`: the real timers (`systemctl list-timers -o json`)
  and Proxmox backup jobs (`pvesh get /cluster/backup`), refreshed by a
  timer of yours. The view shows the real next and last runs; Drift lists
  `schedule_unknown`, `schedule_missing`, `schedule_no_playbook`,
  `schedule_differs` and `live_schedules:stale`.
- `GET /api/schedule`: the view's data as JSON (signed-in user, or the
  `export_token_file` token); `schedule` is also in `--json` and
  `/api/export`.
- `schedules_file`, `timezones` and `display_timezone` are also read from
  `.cairn-iac.json`.
- Playbook host patterns now apply `!host` exclusions
  (`lxc:bare_metal:!nas`); `&group` is still skipped.
- Needs Python 3.9+ and the tz database (the Docker image adds `tzdata`).

## 1.12.0 (2026-11-28)

- `bare_metal_group` takes one group name or a list of groups. A machine
  in any of them counts as physical: map column "outside the cluster",
  `physical` in the host table, no "guest" label. A group your upgrade
  playbooks must not target (a Mac, say) can now count as physical
  without joining the group they target.
- `bare_metal_group` is also read from `.cairn-iac.json`, so CI (`--check`),
  `host_table()` and the page agree. In Settings the field is a
  comma-separated list.

## 1.11.0 (2026-11-22)

- New machine writes the host table too: with `host_table` and the
  `<!-- hosts:begin -->` / `<!-- hosts:end -->` markers in that file, the
  table rows between them are written again from the new state (one row
  per inventory host: name, IP, where, role, access), in the same commit.
  The new host no longer fails its own pull request's `--check`
  (`not_in_host_table`). Other lines between the markers are kept; without
  the markers the file is left alone, as before.
- `host_table()` and `put_host_table()` can be called by a script of yours
  that keeps the same table up to date from the command line.

## 1.10.1 (2026-11-20)

- When the sign-in proxy's session has ended (401, or a request sent to its
  portal), the page says nothing was changed and reloads to sign in again,
  instead of showing the browser's error ("Load failed").

## 1.10.0 (2026-11-13)

- `guest_nodes_file` not refreshed for over an hour, or missing, is a drift
  warning (`guest_nodes:stale`): the page says the places and memory use it
  shows may be out of date instead of showing them as current.

## 1.9.0 (2026-11-13)

- With `guest_nodes_file` in Proxmox's list form, a node's memory is judged
  on what its running guests use now, not on the sum of their ceilings (a
  container's memory is a limit, not a reservation): the map shows both, and
  the warning becomes `memory_pressure` (use over 90% of the declared
  capacity) instead of `over_allocated:<node>:memory`. vCPU and disk are
  unchanged; so is everything without the file.

## 1.8.0 (2026-11-13)

- `guest_nodes_file`: a JSON file saying where each guest runs now
  (Proxmox's own `pvesh get /cluster/resources --type vm --output-format json`,
  or `{guest id: node}`), kept fresh by a timer of yours. It wins over Tofu's
  `node_name`, which HA failovers and migrations leave behind: the map, the
  node capacity and its drift warning follow the guests. Without it, nothing
  changes.

## 1.7.0 (2026-11-10)

- What each machine is for: its Tofu `description`, else a `description`
  host variable in the inventory, shown on the machine card, as the tile's
  tooltip, in the search and in the JSON export.
- `require_description`: a host with neither is a drift warning
  (`no_description`); one whose two descriptions differ too
  (`description_mismatch`).
- `host_table`: a Markdown file (a README, a CLAUDE.md) whose table must
  list every inventory host (`not_in_host_table`).
- Both can live in the repository's settings file, so CI checks them.

## 1.6.0 (2026-11-07)

- `export_token_file`: a bearer token that opens `GET /api/export`, the model
  `--json` prints, to read-only aggregators such as Cairn Map.

## 1.5.0 (2026-11-07)

- Updates view: which Renovate update types merge by themselves, from the
  repository's Renovate config (`renovate_file`); the server edits it like
  any change (diff, commit, pull request): tick the types of the rule
  `Cairn IaC: automerge` (`automerge` + `platformAutomerge`), keep a
  dependency out with its reason, allow it again. Rules with automerge off
  are listed, flagged when placed before the automerge rule.
- With `forge_api`, `forge_repo`, `forge_token_file` (Forgejo/Gitea), the
  open Renovate pull requests: updates, CI state, automerge as Renovate set
  it.
- Roles included by other roles (tasks, blocks, `meta` dependencies) now
  count for the play's hosts: machine roles, required roles in Drift, the
  JSON export.

## 1.4.0 (2026-11-07)

- Settings that CI must share with the page live in the repository:
  `repo_settings` (default `.cairn-iac.json`, a JSON file at the root of
  the IaC repository). Its `accepted_findings`, `vcpu_ratio`,
  `node_capacity` and `required_roles` win over the config and the
  server's settings; Settings says which fields the file sets. A value of
  the wrong type is left out, and an unusable file is a drift warning.
- With that file, Accept / Stop accepting edits it like any other change:
  diff, commit, and in `agit` or `branch` mode a pull request, so the
  acceptance counts once merged. Without it (`repo_settings` empty), the
  server's settings keep them, as in 1.3.0.
- README: running `--check` in CI (Forgejo Actions example).

## 1.3.0 (2026-11-07)

- Accept a drift finding (server): a reason is required; the finding stays
  listed, greyed, with its reason, and no longer counts in the menu badge,
  the overview or `--check` (printed as `ok … (accepted: …)`). Stored in
  `accepted_findings` (`{finding id: reason}`), also readable from the
  config file for CI. Each finding now has a stable `id`
  (`kind:machine[:detail]`) that survives a value change.
- `vcpu_ratio` (Settings → Node capacity, default 1): vCPU a node may give
  per declared core, since CPU time is shared; memory and disk stay 1 for 1.

## 1.2.0 (2026-11-07)

- `GET /api/summary` for dashboards such as Homepage, opened by a bearer
  token (`summary_token_file`): machines, firewalls, roles, drift warnings
  and notes, commit, sync error.

## 1.1.1 (2026-11-06)

- Static page: the server-only "New machine" and "Settings" entries are
  hidden again (they showed and led back to the overview).

## 1.1.0 (2026-11-05)

- New machine (server): copy a model's Tofu block, its guest firewall (with
  or without its rules) and its inventory groups into a new machine, plus a
  role if asked, in one commit; checked values, files parsed again, the
  `tofu plan -target` / `apply` commands shown in the preview.
- An edit can now change several files in one commit; the review shows the
  diff of each.
- Machine history (server): the latest commits touching a machine; in
  `agit` mode the pull request description says who proposed it; a role
  goes into the play that already targets exactly that host.
- Node capacity on the machine map (`node_capacity`, memory in GiB, disk
  shown in TB from 1024 GB), a search field (`/`) and the JSON export
  (`--json`, "Download JSON").
- Flows view (who may talk to whom, from the guest firewall rules) and the
  half-open flow finding.
- Drift view and `--check` (exit 1 on a warning, `--json`).
- A Tofu `vm_id` given by a variable no longer stops the page.

## 1.0.0 (2026-11-05)

First release: the page, the server mode (edits, diff, commit and push,
`push` / `branch` / `agit` modes, Settings), the image on ghcr.io.
