#!/bin/sh
base=$(git merge-base HEAD main 2>/dev/null || git merge-base HEAD master 2>/dev/null || echo HEAD)
git --no-pager diff "$base"
for f in $(git ls-files --others --exclude-standard); do git --no-pager diff --no-index /dev/null "$f" || true; done
[ -f .review/evidence.md ] && cat .review/evidence.md || echo "NO EVIDENCE FILE"
exit 0
