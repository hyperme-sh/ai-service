# Integration selection is owned by the central scheduled batch.
test_selection=(--ignore=tests/integration)
if [[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_EVENT_NAME:-}" == schedule && "${GITHUB_REF:-}" == refs/heads/main && "${NIGHTLY_SUITE:-}" == ai-service-installed && "${GITHUB_REPOSITORY:-}" == hyperme-sh/ai-service ]]; then
  test_selection=()
fi
