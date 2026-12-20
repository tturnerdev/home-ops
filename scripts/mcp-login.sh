#!/usr/bin/env bash
set -Eeuo pipefail

# Signs an MCP server (kubernetes/apps/mcp) in to the service behind it, for a
# server whose sign-in is interactive (amazon: the Amazon session that
# amazon-orders-mcp reads). Creates a Job from the app's suspended
# <app>-login CronJob, whose pod runs beside the server on its volume, waits
# for the pod, then runs the pod's $LOGIN_COMMAND in it on this terminal. The
# Job is deleted on exit.
#
#   mcp-login.sh [app] [NAME=value ...]    app defaults to amazon
#
# NAME=value pairs are set in the sign-in command's environment, for the
# service's own settings: for amazon, AMAZON_ACCOUNT=<name> signs in another
# Amazon account by that name, and AMAZON_DOMAIN=<site> another Amazon site.
# Secrets never go here: type them at the prompts.

source "$(dirname "${0}")/lib/common.sh"

NAMESPACE=mcp
JOB=""

# The pod holds the server's volume and waits up to 30 minutes; never leave it
function cleanup() {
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

function main() {
    local app="${1:-amazon}" pod="" deadline arg
    local -a settings=()
    [[ "${app}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || log error "Not an app name" app="${app}"
    shift || true
    for arg in "$@"; do
        [[ "${arg}" =~ ^[A-Z][A-Z0-9_]*=[A-Za-z0-9._@:/+-]+$ ]] \
            || log error "Settings for the sign-in must be NAME=value (letters, digits, ._@:/+-)" setting="${arg%%=*}"
        [[ ! "${arg%%=*}" =~ (PASSWORD|SECRET|TOKEN|OTP|KEY) ]] \
            || log error "Type secrets at the sign-in prompts instead of passing them" setting="${arg%%=*}"
        settings+=("${arg}")
    done
    [[ -t 0 && -t 1 ]] || log error "The sign-in prompts need a terminal; run this from an interactive shell"
    kubectl --namespace "${NAMESPACE}" get cronjob "${app}-login" >/dev/null \
        || log error "No sign-in CronJob for this app" cronjob="${NAMESPACE}/${app}-login"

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

    log info "The prompts below are ${app}'s own sign-in; nothing you type is stored, only the session it saves"
    # Expanded inside the pod: each login image names its own command
    # shellcheck disable=SC2016
    if kubectl --namespace "${NAMESPACE}" exec -it "${pod}" --container app -- \
        env "${settings[@]}" sh -c 'exec $LOGIN_COMMAND'; then
        log info "Signed in; the server uses the saved session from its next call" app="${app}"
    else
        log error "The sign-in did not finish; run the task again" app="${app}"
    fi
}

main "$@"
