---
description: Bug fix workflow — root cause, regression test that fails first, fix, verification and review.
argument-hint: "<bug description>"
allowed-tools: [Agent, Read, Glob, Grep, Bash, Edit, Skill]
---

# /fix — Diagnose and fix a bug

Bug: **$ARGUMENTS**

1. **Diagnose.** Find the root cause yourself when the bug is confined to one area. Use `root-cause-analyst` when it spans layers or the first look doesn't explain it. If the cause is still uncertain, tell the user before changing code.
2. **Reproduce.** Write a regression test and confirm it fails for the right reason. Skip this only if the user agrees.
3. **Fix.** Make small, single-area fixes yourself. Use an expert (`backend-engineer`, `frontend-engineer`, `ai-engineer`, `database-engineer`) for larger ones. Look for the same defect in sibling code paths.
4. **Verify.** Run the regression test and the nearby tests.
5. **Review** per the `review-board` skill.
6. **Commit** through the `git-workflow` skill, which asks the user first.

Report the root cause, the test (failed before, passes now), the files changed and any findings left open.
