#!/bin/sh
# Base: main, then master (v0.2.1 renders the stored base_branch answer instead). Never fall back to HEAD:
# an empty diff reads as a clean review. Always exit 0: a failing !`cmd` aborts the whole skill (spec C6).
base=""
for b in main master; do
  if mb=$(git merge-base HEAD "$b" 2>/dev/null); then base=$mb; break; fi
done
if [ -z "$base" ]; then
  echo "BASE UNRESOLVED: main, master"
  exit 0
fi
# core.quotePath=false: non-ASCII paths print as-is, not "caf\303\251.py" (which names no file)
git -c core.quotePath=false --no-pager diff "$base"
# newline-delimited read keeps paths with spaces intact (POSIX sh has no read -d '')
git -c core.quotePath=false ls-files --others --exclude-standard | while IFS= read -r f; do git -c core.quotePath=false --no-pager diff --no-index /dev/null "$f" || true; done
[ -f .review/evidence.md ] && cat .review/evidence.md || echo "NO EVIDENCE FILE"
exit 0
