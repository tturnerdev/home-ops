#!/usr/bin/env bash
set -Eeuo pipefail

# Signs an MCP server (kubernetes/apps/mcp) in to the service behind it, for a
# server whose sign-in is interactive (amazon: the Amazon session that
# amazon-orders-mcp reads). Creates a Job from the app's suspended
# <app>-login CronJob, whose pod runs beside the server on its volume, waits
# for the pod, then runs the pod's $LOGIN_COMMAND in it on this terminal. The
# Job is deleted on exit. After a successful sign-in it restarts the server
# (deployment/<app>), so the server starts from the new session.
#
#   mcp-login.sh [app] [--browser] [NAME=value ...]    app defaults to amazon
#
# --browser runs the pod's $BROWSER_LOGIN_COMMAND instead, for an app whose
# sign-in pod has a screen (containers/browser-display): the service's own
# sign-in page opens in a browser window on that screen, which this forwards
# to http://localhost:6080 (MCP_LOGIN_PORT picks another port) and opens, for
# you to sign in by hand, challenges and all.
#
# NAME=value pairs are set in the sign-in command's environment, for the
# service's own settings: for amazon, AMAZON_ACCOUNT=<name> signs in another
# Amazon account by that name, and AMAZON_DOMAIN=<site> another Amazon site.
# Secrets never go here: type them at the prompts.

source "$(dirname "${0}")/lib/common.sh"

NAMESPACE=mcp
# The screen's port inside the pod (browser-display's WEB_PORT)
SCREEN_PORT=6080
JOB=""
FORWARD_PID=""

# The pod holds the server's volume and waits up to 30 minutes; never leave it
function cleanup() {
    [[ -z "${FORWARD_PID}" ]] || kill "${FORWARD_PID}" 2>/dev/null || true
    [[ -n "${JOB}" ]] || return 0
    kubectl --namespace "${NAMESPACE}" delete job "${JOB}" --wait=false >/dev/null 2>&1 || true
}

# Shows why the pod never became ready before the Job (and its events) is gone
function not_ready() {
    kubectl --namespace "${NAMESPACE}" get events --field-selector "involvedObject.name=${1}" \
        --sort-by=.lastTimestamp 2>/dev/null | tail -n 5 || true
    log error "The sign-in pod is not ready; it can only run on the server's node, beside a running server pod" \
        pod="${1}"
}

# Whether something here answers on a local port
function port_open() {
    (exec 3<>"/dev/tcp/127.0.0.1/${1}") 2>/dev/null
}

# Forwards the pod's screen to a local port and waits until it answers
function forward_screen() {
    local pod="${1}" port="${2}" deadline
    ! port_open "${port}" \
        || log error "Something here already uses the port; set MCP_LOGIN_PORT to a free one" port="${port}"
    kubectl --namespace "${NAMESPACE}" port-forward "pod/${pod}" "${port}:${SCREEN_PORT}" >/dev/null 2>&1 &
    FORWARD_PID=$!
    deadline=$((SECONDS + 30))
    until port_open "${port}"; do
        kill -0 "${FORWARD_PID}" 2>/dev/null || log error "Could not forward the sign-in screen" pod="${pod}"
        ((SECONDS < deadline)) || log error "The sign-in screen did not answer" pod="${pod}"
        sleep 1
    done
}

# Restarts the server after a sign-in, so it starts from the new session: a
# server may hold on to the session it loaded (amazon-orders-mcp 3.0.4 keeps
# reporting a session Amazon rejected until it restarts). The sign-in pod goes
# first, so the server's RWO volume is free on whichever node the new server
# pod lands on.
function restart_server() {
    local app="${1}"
    if ! kubectl --namespace "${NAMESPACE}" get deployment "${app}" >/dev/null 2>&1; then
        log warn "No server Deployment to restart; it has to pick up the new session itself" deployment="${app}"
        return 0
    fi
    kubectl --namespace "${NAMESPACE}" delete job "${JOB}" --cascade=foreground --wait=true --timeout=120s \
        >/dev/null 2>&1 || true
    JOB=""
    log info "Restarting the server so it loads the new session" deployment="${app}"
    kubectl --namespace "${NAMESPACE}" rollout restart deployment "${app}" >/dev/null
    kubectl --namespace "${NAMESPACE}" rollout status deployment "${app}" --timeout=300s >/dev/null \
        || log error "The server did not come back after its restart; check its pod" deployment="${app}"
}

# Best effort: Windows' browser from WSL, macOS's, or a Linux desktop's
function open_url() {
    local opener
    for opener in wslview explorer.exe xdg-open; do
        if command -v "${opener}" >/dev/null 2>&1; then
            "${opener}" "${1}" >/dev/null 2>&1 || true
            return 0
        fi
    done
    [[ "$(uname -s)" != Darwin ]] || open "${1}" >/dev/null 2>&1 || true
}

function main() {
    local app="${1:-amazon}" pod="" deadline arg browser=false port="${MCP_LOGIN_PORT:-6080}" url
    local -a settings=()
    [[ "${app}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || log error "Not an app name" app="${app}"
    shift || true
    for arg in "$@"; do
        if [[ "${arg}" == "--browser" ]]; then
            browser=true
            continue
        fi
        [[ "${arg}" =~ ^[A-Z][A-Z0-9_]*=[A-Za-z0-9._@:/+-]+$ ]] \
            || log error "Settings for the sign-in must be NAME=value (letters, digits, ._@:/+-)" setting="${arg%%=*}"
        [[ ! "${arg%%=*}" =~ (PASSWORD|SECRET|TOKEN|OTP|KEY) ]] \
            || log error "Type secrets at the sign-in prompts instead of passing them" setting="${arg%%=*}"
        settings+=("${arg}")
    done
    if [[ ! "${port}" =~ ^[0-9]+$ ]] || ((port < 1024 || port > 65535)); then
        log error "MCP_LOGIN_PORT must be a port number from 1024 to 65535" port="${port}"
    fi
    [[ -t 0 && -t 1 ]] || log error "The sign-in prompts need a terminal; run this from an interactive shell"
    kubectl --namespace "${NAMESPACE}" get cronjob "${app}-login" >/dev/null \
        || log error "No sign-in CronJob for this app" cronjob="${NAMESPACE}/${app}-login"
    if [[ "${browser}" == true ]]; then
        # The pod needs both a screen and a command that opens a window on it
        local spec=.spec.jobTemplate.spec.template.spec found
        found=$(kubectl --namespace "${NAMESPACE}" get cronjob "${app}-login" --output "jsonpath=\
{${spec}.containers[?(@.name==\"app\")].env[?(@.name==\"BROWSER_LOGIN_COMMAND\")].name} \
{${spec}.initContainers[?(@.name==\"display\")].name}{${spec}.containers[?(@.name==\"display\")].name}")
        [[ "${found}" == "BROWSER_LOGIN_COMMAND display" ]] \
            || log error "This app's sign-in pod has no browser sign-in (a display container and BROWSER_LOGIN_COMMAND)" app="${app}"
    fi

    trap cleanup EXIT
    JOB="${app}-login-$(date +%Y%m%d-%H%M%S)"
    kubectl --namespace "${NAMESPACE}" create job "${JOB}" --from="cronjob/${app}-login" >/dev/null
    log info "Waiting for the sign-in pod (the first run pulls its image)" job="${JOB}"

    # kubectl wait fails at once while no pod matches, so wait for one to exist first
    deadline=$((SECONDS + 300))
    until [[ -n "${pod}" ]]; do
        ((SECONDS < deadline)) || log error "The Job created no pod" job="${JOB}"
        sleep 2
        pod=$(kubectl --namespace "${NAMESPACE}" get pod --selector "batch.kubernetes.io/job-name=${JOB}" \
            --output jsonpath='{.items[0].metadata.name}' 2>/dev/null) || true
    done
    kubectl --namespace "${NAMESPACE}" wait "pod/${pod}" --for=condition=Ready \
        --timeout="$((deadline > SECONDS ? deadline - SECONDS : 1))s" >/dev/null || not_ready "${pod}"

    # Expanded inside the pod: each login image names its own commands
    # shellcheck disable=SC2016
    local command='exec $LOGIN_COMMAND'
    if [[ "${browser}" == true ]]; then
        forward_screen "${pod}" "${port}"
        url="http://localhost:${port}"
        open_url "${url}"
        log info "The sign-in screen is open at ${url}; it stays blank until the sign-in starts"
        read -r -p "Press Enter to start the sign-in, then sign in on that screen: " _
        log info "Sign in on ${app}'s own page on the screen; nothing you type is stored, only the session it saves"
        # shellcheck disable=SC2016
        command='exec $BROWSER_LOGIN_COMMAND'
    else
        log info "The prompts below are ${app}'s own sign-in; nothing you type is stored, only the session it saves"
    fi
    if ! kubectl --namespace "${NAMESPACE}" exec -it "${pod}" --container app -- \
        env "${settings[@]}" sh -c "${command}"; then
        log error "The sign-in did not finish; run the task again" app="${app}"
    fi
    restart_server "${app}"
    log info "Signed in; the server is using the new session" app="${app}"
}

main "$@"
