#!/usr/bin/env bash
set -Eeuo pipefail

# Runs odoo-reports.py against this cluster's Odoo (kubernetes/apps/default/odoo)
# as its admin user. What it sets up and why: the script's header and the
# "Financial reports" section of the odoo README.
#
#   odoo-reports.sh setup [--install] [--force]
#   odoo-reports.sh check [--out DIR] [--date YYYY-MM-DD]
#
# ODOO_PW overrides the password, for when the admin's has been changed in Odoo
# (the one in SOPS is only read on the boot that creates the database).

source "$(dirname "${0}")/lib/common.sh"

ROOT_DIR="$(git -C "$(dirname "${0}")" rev-parse --show-toplevel)"
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-${ROOT_DIR}/age.key}"

check_cli python3 sops

# The hostname is odoo.<SECRET_DOMAIN>; the zone lives only in cluster-secrets
function odoo_url() {
    local domain
    domain=$(sops --decrypt --extract '["stringData"]["SECRET_DOMAIN"]' \
        "${ROOT_DIR}/kubernetes/components/common/cluster-secrets.sops.yaml")
    printf 'https://odoo.%s' "${domain}"
}
ODOO_URL="${ODOO_URL:-$(odoo_url)}"

if [[ -z "${ODOO_PW-}" ]]; then
    ODOO_PW=$(sops --decrypt --extract '["stringData"]["ADMIN_LOGIN_PASSWORD"]' \
        "${ROOT_DIR}/kubernetes/apps/default/odoo/app/secret.sops.yaml")
fi
export ODOO_PW

# -B: no __pycache__ next to the script
exec python3 -B "$(dirname "${0}")/odoo-reports.py" "${ODOO_URL}" "${@}"
