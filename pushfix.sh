#!/bin/bash
# Commit the code + a freshly seeded state.json on top of the newest main, retrying if the
# running pilot pushes in between.
cd /tmp/repo || exit 1
export GH_TOKEN="$(tr -d '\n' < /home/sandbox/.vault/github-token-anchorline-pilot-19ae46/password)"
AUTH="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
MSG="Read a dated evaluator change as written: schedule it, never report an unchanged value as applied"

git reset --hard -q 04ab50d 2>/dev/null
for attempt in 1 2 3 4; do
  git cherry-pick --abort 2>/dev/null
  git reset --hard -q HEAD 2>/dev/null
  git fetch -q origin main || exit 1
  git reset --hard -q origin/main
  if ! git cherry-pick --no-commit 04ab50d >/dev/null 2>&1; then
    # state.json conflicted: keep the pilot's newest state, then seed it
    git checkout HEAD -- state.json 2>/dev/null
  fi
  python3 seed2.py state.json || exit 1
  git add -A
  git commit -q -m "$MSG" || true
  if git -c http.extraheader="AUTHORIZATION: basic $AUTH" push -q origin HEAD:main; then
    echo "PUSHED attempt $attempt"
    git log --oneline -3
    exit 0
  fi
  echo "retry $attempt"
  sleep 20
done
echo "PUSH FAILED after retries"
exit 1
