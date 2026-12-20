#!/usr/bin/env bash
# CI's browser install for tests/browser (ci.yml: the test job and smoke (web)), run from tests/browser:
#   bash ../../scripts/playwright_browser.sh prepare   # npm ci; writes version= and os= for the cache key
#   bash ../../scripts/playwright_browser.sh install   # chromium and its OS packages, retried once
# `install` always runs `playwright install --with-deps`: on a restored ~/.cache/ms-playwright it skips the download
# and does only the apt work, and it repairs an incomplete cache. The retry covers a transient failure only: a runner
# whose apt has no Ubuntu source fails both tries.
set -Eeuo pipefail

case "${1:-}" in
  prepare)
    npm ci
    # An empty value fails here rather than giving a cache key without it.
    version=$(node -p "require('./package-lock.json').packages['node_modules/playwright']?.version ?? ''")
    # shellcheck source=/dev/null
    os=$(. /etc/os-release && [ -n "${ID:-}" ] && [ -n "${VERSION_ID:-}" ] && echo "$ID-$VERSION_ID")
    test -n "$version"
    test -n "$os"
    { echo "version=$version"; echo "os=$os"; } >> "$GITHUB_OUTPUT"
    ;;
  install)
    npx playwright install --with-deps chromium || {
      echo "::warning::Playwright install failed; retrying once in 20s"
      sleep 20
      npx playwright install --with-deps chromium
    }
    ;;
  *)
    echo "usage: $0 prepare|install" >&2
    exit 2
    ;;
esac
