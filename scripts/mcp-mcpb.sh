#!/usr/bin/env bash
set -Eeuo pipefail

# Builds a Claude Desktop extension (an MCP Bundle, .mcpb) for one MCP server
# behind the MCP gateway (kubernetes/apps/mcp), from the template in
# clients/mcpb-bridge. The server's URL goes into the manifest and every
# dependency is installed from the template's lockfile into the bundle, so the
# extension runs on Claude Desktop's built-in Node.js and downloads nothing.
# A bundle holds the real URL, so it is written outside git.
#
#   mcp-mcpb.sh <app> [name] [title]
#
#   app     the server's app name: its URL is https://<app>.mcp.<SECRET_DOMAIN>/mcp
#   name    the extension's name and file name (default: app)
#   title   the name Claude Desktop shows (default: name in title case)
#
# OUT_DIR (default ~/backups/home-ops/mcp/mcpb, created mode 700) receives
# <name>.mcpb, mode 600.

source "$(dirname "${0}")/lib/common.sh"

ROOT_DIR="$(git -C "$(dirname "${0}")" rev-parse --show-toplevel)"
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-${ROOT_DIR}/age.key}"
TEMPLATE_DIR="${ROOT_DIR}/clients/mcpb-bridge"
OUT_DIR="${OUT_DIR:-${HOME}/backups/home-ops/mcp/mcpb}"
# The packer runs from npx, pinned here
# renovate: datasource=npm depName=@anthropic-ai/mcpb
MCPB_VERSION=2.1.2
NAME_PATTERN='^[a-z0-9]([-a-z0-9]*[a-z0-9])?$'
STAGE=""

function cleanup() {
    [[ -z "${STAGE}" ]] || rm -rf "${STAGE}"
}

# amazon-orders -> Amazon Orders
function title_case() {
    local word out=""
    local -a words
    IFS=- read -ra words <<<"${1}"
    for word in "${words[@]}"; do
        out+="${out:+ }${word^}"
    done
    printf '%s' "${out}"
}

# The hostname is <app>.mcp.<SECRET_DOMAIN>; the zone lives only in cluster-secrets.
# Runs in a command substitution, where set -e does not apply
function server_url() {
    local domain
    domain=$(sops --decrypt --extract '["stringData"]["SECRET_DOMAIN"]' \
        "${ROOT_DIR}/kubernetes/components/common/cluster-secrets.sops.yaml") || return 1
    [[ "${domain}" =~ ^[a-z0-9.-]+\.[a-z]+$ ]] || return 1
    printf 'https://%s.mcp.%s/mcp' "${1}" "${domain}"
}

function mcpb() {
    npx --yes "@anthropic-ai/mcpb@${MCPB_VERSION}" "$@"
}

# Fills the template's {{PLACEHOLDERS}}; fails on any left unfilled
function render_manifest() {
    local left
    jq --arg name "${1}" --arg title "${2}" --arg version "${3}" --arg description "${4}" --arg url "${5}" '
        walk(if type == "string" then
            gsub("\\{\\{NAME\\}\\}"; $name)
            | gsub("\\{\\{DISPLAY_NAME\\}\\}"; $title)
            | gsub("\\{\\{VERSION\\}\\}"; $version)
            | gsub("\\{\\{DESCRIPTION\\}\\}"; $description)
            | gsub("\\{\\{SERVER_URL\\}\\}"; $url)
        else . end)' "${TEMPLATE_DIR}/manifest.template.json" >"${6}"
    left=$(jq '[.. | strings | select(test("\\{\\{[A-Z_]+\\}\\}"))] | length' "${6}")
    [[ "${left}" == 0 ]] || log error "The manifest template has a placeholder this script does not fill"
}

# Only the manifest, package.json, the entry point and the vendored
# dependencies belong in a bundle
function check_bundle() {
    local entries top
    entries=$(unzip -Z1 "${1}")
    for top in manifest.json server/index.js node_modules/mcp-remote/package.json; do
        grep -qxF "${top}" <<<"${entries}" || log error "The bundle lacks ${top}" bundle="${1}"
    done
    top=$(cut -d/ -f1 <<<"${entries}" | sort -u | grep -vxE 'manifest\.json|package\.json|server|node_modules' || true)
    [[ -z "${top}" ]] || log error "The bundle has unexpected entries" entries="${top//$'\n'/ }"
}

function main() {
    local app="${1:-}" name="${2:-}" title="${3:-}" url version bundle_dir bundle
    [[ "${app}" =~ ${NAME_PATTERN} ]] || log error "Not an app name" app="${app}"
    name="${name:-${app}}"
    [[ "${name}" =~ ${NAME_PATTERN} ]] || log error "The name may hold lowercase letters, digits and dashes only" name="${name}"
    title="${title:-$(title_case "${name}")}"
    [[ "${title}" != *[[:cntrl:]]* ]] || log error "The title has control characters"
    check_cli jq node npm npx sops unzip sha256sum

    url=$(server_url "${app}") || log error "Could not read SECRET_DOMAIN from cluster-secrets with sops"
    version=$(jq -r .version "${TEMPLATE_DIR}/package.json")
    [[ "${version}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || log error "The template's package.json has no x.y.z version"

    trap cleanup EXIT
    STAGE=$(mktemp -d "${TMPDIR:-/tmp}/mcpb-${name}.XXXXXX")
    bundle_dir="${STAGE}/bundle"
    mkdir "${bundle_dir}"
    # Plain modes in the archive: a checkout on a Windows drive shows every file as 777
    cp -R --no-preserve=mode "${TEMPLATE_DIR}/server" "${TEMPLATE_DIR}/package.json" \
        "${TEMPLATE_DIR}/package-lock.json" "${bundle_dir}/"
    render_manifest "${name}" "${title}" "${version}" \
        "${title} from the home MCP gateway (home network or VPN only)" "${url}" "${bundle_dir}/manifest.json"

    log info "Installing the dependencies from the lockfile" node="$(node --version)" npm="$(npm --version)"
    (cd "${bundle_dir}" && npm ci --omit=dev --ignore-scripts --no-audit --no-fund)

    # From inside the bundle, so that pack lists the archive's paths as they are
    log info "Validating and packing" packer="@anthropic-ai/mcpb@${MCPB_VERSION}"
    (cd "${bundle_dir}" && mcpb validate manifest.json && mcpb pack . "${STAGE}/${name}.mcpb")
    check_bundle "${STAGE}/${name}.mcpb"

    if [[ ! -d "${OUT_DIR}" ]]; then
        mkdir -p "$(dirname "${OUT_DIR}")"
        mkdir -m 700 "${OUT_DIR}"
    fi
    bundle="${OUT_DIR}/${name}.mcpb"
    install -m 600 "${STAGE}/${name}.mcpb" "${bundle}"
    log info "Built the extension" bundle="${bundle}" version="${version}" \
        server="https://${app}.mcp.<SECRET_DOMAIN>/mcp" size="$(du -h "${bundle}" | cut -f1)" \
        sha256="$(sha256sum "${bundle}" | cut -d' ' -f1)"
    log info "Install it from a local folder on the desktop (not \\\\wsl.localhost); see clients/mcpb-bridge/README.md"
}

main "$@"
