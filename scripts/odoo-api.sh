#!/usr/bin/env bash
set -Eeuo pipefail

# Calls Odoo's JSON-2 API (kubernetes/apps/default/odoo) as its `claude-agent`
# service user, for AI agents and scripts. Prints the JSON response and exits
# non-zero on an HTTP error. See "Agent access" in the odoo README.
#
#   odoo-api.sh <model> <method> ['<JSON body>']
#   odoo-api.sh res.partner search_read '{"domain": [["customer_rank", ">", 0]], "fields": ["name"], "limit": 5}'
#   odoo-api.sh account.move action_post '{"ids": [42]}'
#   odoo-api.sh mis.report.instance compute '{"ids": [1]}'    # a statement, as data
#   odoo-api.sh --doc                # every model
#   odoo-api.sh --doc account.move   # one model's fields and methods
#
# The body holds the method's arguments by name, plus "ids" for a method on
# records and an optional "context". One call is one transaction: it commits on
# success and rolls back on error. Only public methods can be called.
#
# ODOO_URL and ODOO_AGENT_API_KEY override the lookups below, for a session that
# has them from its own credential store instead of this repository's.

source "$(dirname "${0}")/lib/common.sh"

ROOT_DIR="$(git -C "$(dirname "${0}")" rev-parse --show-toplevel)"
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-${ROOT_DIR}/age.key}"

check_cli curl

if [[ -z "${ODOO_URL-}" ]]; then
    # The hostname is odoo.<SECRET_DOMAIN>; the zone lives only in cluster-secrets
    ODOO_URL="https://odoo.$(sops --decrypt --extract '["stringData"]["SECRET_DOMAIN"]' \
        "${ROOT_DIR}/kubernetes/components/common/cluster-secrets.sops.yaml")"
fi
if [[ -z "${ODOO_AGENT_API_KEY-}" ]]; then
    ODOO_AGENT_API_KEY=$(sops --decrypt --extract '["stringData"]["ODOO_AGENT_API_KEY"]' \
        "${ROOT_DIR}/kubernetes/apps/default/odoo/agent-access.sops.yaml")
fi

# The key goes to curl in a config on stdin, never on a command line
function request() {
    curl --silent --show-error --fail-with-body --max-time "${ODOO_API_TIMEOUT:-300}" --config - "${@}" <<CONFIG
header = "Authorization: bearer ${ODOO_AGENT_API_KEY}"
header = "X-Odoo-Database: ${ODOO_DB:-odoo}"
CONFIG
}

if [[ "${1-}" == "--doc" ]]; then
    request "${ODOO_URL}/doc-bearer/${2:-index}.json"
elif [[ $# -ge 2 ]]; then
    request --header 'Content-Type: application/json' --data "${3:-{\}}" "${ODOO_URL}/json/2/${1}/${2}"
else
    sed -n '4,20p' "${0}" | sed 's/^# \{0,1\}//'
    exit 2
fi
echo
