---
name: isolated-review
description: Independent review of the current change against its base branch, isolated from this conversation.
context: fork
agent: scaffold-reviewer
background: false
allowed-tools: Bash(./scripts/scaffold/review-diff.sh)
---
Review the change below against the project rubric and constitution. The evidence section at the end is the implementer's claim, to be falsified against the diff.

Commits not yet on `origin/<base>` enter the review: the diff starts where HEAD meets `origin/<base>`, so unpushed commits on the local base branch are part of it.

!`./scripts/scaffold/review-diff.sh`
