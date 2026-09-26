#!/bin/sh
base=$(git merge-base HEAD main 2>/dev/null || git merge-base HEAD master 2>/dev/null || echo HEAD)
git --no-pager diff "$base"
# newline-delimited read keeps paths with spaces intact (POSIX sh has no read -d '')
git ls-files --others --exclude-standard | while IFS= read -r f; do git --no-pager diff --no-index /dev/null "$f" || true; done
[ -f .review/evidence.md ] && cat .review/evidence.md || echo "NO EVIDENCE FILE"
exit 0
