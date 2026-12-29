---
description: Review the current diff with code-reviewer plus the specialist its main risk calls for; with --fix, fix the serious findings and re-check once.
argument-hint: "[--fix] [base-ref]"
allowed-tools: [Agent, Read, Glob, Grep, Bash, Edit, Skill]
---

# /review — Review the current diff

Args: **$ARGUMENTS** (optional `--fix`; optional base ref, default `develop`)

1. **Scope.** Take the changes since the base (`git diff <base>...HEAD`) plus uncommitted and untracked files.
2. **Review.** Choose and run the auditors per the `review-board` skill.
3. **Report.** Merge duplicates, check the serious findings against the code, and give one list sorted by severity with `file:line`, problem and fix. Name the auditors you ran.
4. **With `--fix`:** follow the skill's fix loop for CRITICAL/HIGH findings. Leave the rest as follow-ups unless the user asks.

This command never commits or pushes.
