#!/usr/bin/env bash
# CI's browser install for tests/browser (ci.yml: the test job and smoke (web)), run from tests/browser:
#   bash ../../scripts/playwright_browser.sh prepare   # npm ci; writes version= and os= for the cache key
#   bash ../../scripts/playwright_browser.sh install   # verify headless Chromium, repairing missing OS packages if needed
set -Eeuo pipefail

launch_chromium() {
  node -e 'require("playwright").chromium.launch().then(browser => browser.close()).catch(error => {
    console.error(error);
    process.exit(1);
  })'
}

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
    # All browser flows use chromium.launch() in headless mode. Avoid apt when the runner can already launch it.
    if npx playwright install --only-shell chromium && launch_chromium; then
      exit 0
    fi
    echo "::warning::Chromium unavailable; installing browser and system dependencies"
    npx playwright install --only-shell --with-deps chromium || {
      echo "::warning::Playwright install failed; retrying once in 20s"
      sleep 20
      npx playwright install --only-shell --with-deps chromium
    }
    launch_chromium
    ;;
  *)
    echo "usage: $0 prepare|install" >&2
    exit 2
    ;;
esac
