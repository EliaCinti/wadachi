#!/bin/bash
# Prova di mutazione: i test introdotti da ogni commit di correzione, eseguiti
# sul commit PRECEDENTE (codice senza la correzione), con gli helper del commit
# di correzione. Un test utile deve fallire lì e passare sul commit di correzione.
# Uso: mutation_matrix.sh <repo> <venv-python> <scratch>
set -u
REPO=$1; PY=$2; S=$3
run() { # fix prev files...
  local fix=$1 prev=$2; shift 2
  local d="$S/mut-$fix"; rm -rf "$d"; mkdir -p "$d"
  git -C "$REPO" archive "$prev" | tar -x -C "$d"
  for f in tests/server_test_helpers.py tests/crash_scenarios.py tests/uds_fixtures.py "$@"; do
    git -C "$REPO" show "$fix:$f" > "$d/$f" 2>/dev/null || rm -f "$d/$f"
  done
  echo "== correzione $fix · test eseguiti su $prev"
  (cd "$d" && env -i HOME="$S/env/home" TMPDIR="$S/env/tmp" PATH=/usr/bin:/bin PYTHONPATH="$d" \
     HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
     "$PY" -m pytest -p no:cacheprovider -q --tb=no -rA "$@" 2>&1 \
     | grep -E "^(PASSED|FAILED|ERROR) |passed|failed|error" | grep -v Deprecation)
}
run c8d1ef5 725ce9c tests/test_server_durability.py
run babdf3e c8d1ef5 tests/test_server_control_plane.py
run 8efdd0b babdf3e tests/test_server_work_limits.py
run 3b78639 8efdd0b tests/test_server_uds_layout.py
run c10ffa8 3b78639 tests/test_server_keyrings.py
run 1393d5d c10ffa8 tests/test_server_scope_ranking.py
run f6676df 1393d5d tests/test_server_labels_and_acl.py
run 67dc110 f6676df tests/test_server_audit_chain.py
run 80636c7 67dc110 tests/test_server_mcp_lifecycle.py
run 80636c7 67dc110 tests/test_server_mcp_e2e.py
