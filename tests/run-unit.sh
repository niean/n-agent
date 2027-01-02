#!/bin/sh
cd "$(dirname "$0")/.." || exit 1
mkdir -p locals/harness_tmp || exit 1

# Chrome controller and stream event tests use 80 ms and 150 ms deadlines.
# Run them before parallel workers compete for CPU time.
chrome_tests=tests/infrastructure/test_host_chrome_controller.py
stream_tests=tests/application/test_agent_graph_stream_events.py
serial_status=0
parallel_status=0
python -m pytest -q "$chrome_tests" "$stream_tests" || serial_status=$?
python -m pytest -q -n "${PYTEST_WORKERS:-8}" --dist=worksteal \
    --ignore="$chrome_tests" --ignore="$stream_tests" || parallel_status=$?

# Always run both phases and preserve the first nonzero pytest exit code.
if [ "$serial_status" -ne 0 ]; then
    exit "$serial_status"
fi
exit "$parallel_status"
