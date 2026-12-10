---
name: browser-cli-delivery
description: Orchestrate Browser CLI exploration, convergence, validation, and optional automation packaging for reusable web tasks.
---

# Browser CLI Delivery

## Overview

Use this as the main entrypoint for a reusable Browser CLI web task. Choose
the deliverable from the user's request. A local task consists of
`task.py + task.meta.json`; add a configuration or publish when requested.

## When to Use

Use this skill when:

- the user wants a reusable browser task
- the work may require exploration, iteration, and validation
- the final deliverable should match Browser CLI task artifacts

Do not use this skill when:

- one-off browsing is enough
- the task is not Browser CLI based
- the work is already scoped to only one lower-level skill

## Hard Rules

- call `browser-cli-explore` when evidence is missing
- call `browser-cli-converge` when the success path is validated
- use `browser-cli read` for a one-shot content-first capture; use Explore's
  interactive workflow to validate browser actions
- If validation fails because evidence is missing, go back to explore
- proceed on authorization the user has already given. Ask only when a needed
  decision about publishing, scheduling or a site action remains unresolved.

## Phase Order

1. Preflight: confirm Browser CLI, Python environment, login/profile, and site assumptions
2. Explore: call `browser-cli-explore` to choose the smallest reliable Browser CLI signal, validate the task mode, and capture feedback
3. Converge: call `browser-cli-converge` to encode the stable path in `task.py`
4. Run `browser-cli task validate DIR` to check metadata and import the entry
   point. Module-level code runs during import. `run()` runs only during task
   execution. Keep browser actions and writes there.
5. Use `browser-cli task run DIR --set KEY=VALUE` with permitted inputs. Check
   the exit code, outer `ok`, and the task's business result (such as `data.ok`
   and the verified item count). For a safe fixture, report what it proved and
   which checks still need the real site.
6. Before handoff, follow Explore's tab cleanup steps for any tabs opened during
   exploration or validation. Reuse the same `X_AGENT_ID` and keep any tabs the
   user wants left open.

## Deliver a local task

Run `browser-cli task template --print` and use its `task.py` and
`task.meta.json` sections as starting points. Deliver those customized files,
the inputs and run command, and the validation and run results.

## Deliver a configuration

Add a reviewable `automation.toml` for the task. Check its inputs, schedule,
timezone, output paths, hooks, and retry behavior. To scaffold the complete
bundle, choose a new directory in `scaffold_dir`. This writes three files,
including a manual schedule in UTC, without starting the automation service.

<!-- example: template-bundle -->
```bash
browser-cli task template --output "$scaffold_dir"
```

## Publish an authorized automation

Review the actual source manifest and task before running
`browser-cli automation publish DIR`. Publication also validates and imports
the task module. It creates an immutable version, starts or reuses the local
automation service, and imports the version with `enabled=true`. With an
existing `automation.toml`, the snapshot preserves its supported settings.
With no source manifest, publication generates a manual schedule in UTC.
Enabled manual schedules run when triggered. An enabled recurring schedule
can run when due, including on republish, so check the schedule, timezone,
inputs, hooks, and authorized site actions first.

<!-- example: publish-and-inspect -->
```bash
receipt=$(browser-cli automation publish "$task_dir") || {
  rc=$?
  printf '%s\n' "$receipt" >&2
  exit "$rc"
}
automation_id=$(jq -er '.data.published.automation_id' <<< "$receipt") || exit $?
version=$(jq -er '.data.published.version' <<< "$receipt") || exit $?
jq -e '.data | {published, enabled: .service.enabled, next_run_at: .service.next_run_at}' <<< "$receipt"
browser-cli automation inspect "$automation_id" --version "$version"
```

Check `data.published.manifest_source` in the receipt (`task_dir` or
`generated_defaults`) and `data.service.enabled`. Inspect shows the selected
snapshot and current configuration. To recheck the live enabled state and
next run time, use `automation list`. Report the automation ID, version,
manifest source, schedule and enabled state. If import fails after the
snapshot is written, check the published versions and service state before
deciding whether to publish again.
