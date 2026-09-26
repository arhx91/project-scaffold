---
name: isolated-review
description: Independent review of the current change against its base branch, isolated from this conversation.
context: fork
agent: reviewer
background: false
allowed-tools: Bash(./scripts/review-diff.sh)
---
Review the change below against the project rubric and constitution. The evidence section at the end is the implementer's claim, to be falsified against the diff.

!`./scripts/review-diff.sh`
