#!/usr/bin/env bash
# Wave 8 frontend gate: full vitest then production build, both must exit 0.
set -u
MASTER="$(cd "$(dirname "$0")" && pwd)"
cd /d/Atlas/frontend || exit 2
TEMP="D:\\Atlas\\.tmp\\w8-gate\\frontend" TMP="D:\\Atlas\\.tmp\\w8-gate\\frontend" \
  npx vitest run --root . > "$MASTER/final-vitest.log" 2>&1
vitest_exit=$?
echo "VITEST_EXIT:$vitest_exit" >> "$MASTER/final-vitest.log"
TEMP="D:\\Atlas\\.tmp\\w8-gate\\frontend" TMP="D:\\Atlas\\.tmp\\w8-gate\\frontend" \
  npm run build > "$MASTER/final-build.log" 2>&1
build_exit=$?
echo "BUILD_EXIT:$build_exit" >> "$MASTER/final-build.log"
tail -20 "$MASTER/final-vitest.log"
tail -20 "$MASTER/final-build.log"
echo "vitest=$vitest_exit build=$build_exit"
exit $(( vitest_exit || build_exit ))