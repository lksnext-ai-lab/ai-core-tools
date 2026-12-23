---
description: Execute a spec's plan step by step, with tests, a risk-based review and confirmation-gated commits.
argument-hint: "<slug> [step]"
allowed-tools: [Agent, Read, Glob, Grep, Bash, Edit, Skill]
---

# /implement — Execute a plan

Target: **$ARGUMENTS** (spec slug, optionally a single `step_NNN`)

## Setup

1. Read `.claude/specs/<slug>/plan.md` and `status.yaml` (create it from the `spec-driven` template if missing). Without a plan, point the user to `/spec` or `/plan` and stop.
2. Start from a clean working tree on a feature branch (`git-workflow` skill), and set the spec to `in-progress`.

## For each pending step, in dependency order

1. **Implement.** Make small, single-area steps yourself. Give larger ones to the expert named in the plan, with the step's full task. Run the commands the expert lists.
2. **Verify.** Run the tests that cover the step.
3. **Review** per the `review-board` skill. The plan's auditors are a suggestion; choose from the actual diff. Small, closely related steps can share one review, before any of them is committed.
4. **Commit** through the `git-workflow` skill, which asks the user first. Stage only this step's files, never `.claude/specs/`.
5. Update `status.yaml`. If serious findings remain after the re-check, mark the step `needs-revision` and ask the user how to continue.

## Finish

Review the full branch diff once if it has several steps: problems between steps don't show up in single-step reviews. Then set the spec to `implemented`, offer to push and open a PR (each asks first), and report the steps done, findings fixed and follow-ups.
