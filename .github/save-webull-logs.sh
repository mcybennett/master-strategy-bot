#!/usr/bin/env bash
# Commits logs/webull and pushes it, trying again if another bot pushed first.
git config user.name "webull-bot"
git config user.email "webull-bot@users.noreply.github.com"
[ -d logs/webull ] && git add logs/webull
git diff --cached --quiet && exit 0
git commit -m "Webull bot logs $(date -u +%F)"
for i in 1 2 3; do
  git pull --rebase && git push && exit 0
  git rebase --abort 2>/dev/null || true
  sleep 5
done
exit 1
