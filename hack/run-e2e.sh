#!/usr/bin/env bash

# Copyright 2026 The Agent Substrate Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

set -o errexit -o nounset -o pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "${ROOT}"

if [[ -r .ate-dev-env.sh ]] && [[ -z "${NO_DEV_ENV:-}" ]]; then
	source .ate-dev-env.sh
fi

# Suites and top-level tests whose behavior depends on preview gates. Kept in
# sync with internal/e2e/suites by TestPreviewOnlyFilter in internal/e2e.
preview_target_paths=(
    ./internal/e2e/suites/combinedvolumes
    ./internal/e2e/suites/demo
    ./internal/e2e/suites/egressmitm
    ./internal/e2e/suites/networking
    ./internal/e2e/suites/snapshotcredentials
)
preview_tests=(
    TestActorEgressMITMTrust
    TestActorSnapshotLifecycle
    TestCombinedVolumes
    TestDeleteRunningActorWithExternalVolume
    TestExternalVolumeLifecycle
    TestExternalVolume_NodeMigration
    TestGoldenBootEgress
    TestIngressCache_BodyBypassesCache
    TestIngressCache_GRPCBypassesCache
    TestIngressCache_HitAndTTL
    TestIngressCache_NoRouterReplay
    TestIngressCache_NoRouterReplayMidFlightSuspend
    TestIngressCache_StaleHitReplaysAfterSuspend
    TestIngressCache_SuspendMidRequestIsNotReplayed
    TestRepointMovesTheGrant
)

join_by() {
    local IFS="$1"
    shift
    echo "$*"
}

show_help() {
    cat <<EOF
Usage: $0 [target-path] [--preview-only] [go-test-flags] [-args [e2e-flags]]

Runs End-to-End tests.

The target cluster must be installed with --e2e-tuning (or
ATE_INSTALL_E2E_TUNING=true) so atelet uses the shorter E2E snapshot delays
instead of its 5m production default.

The optional "target-path" must be the first argument and must start with
"./internal/e2e" or "internal/e2e". It defaults to "./internal/e2e/suites/...".

Arguments before "-args" (excluding the target-path and --preview-only) are
passed directly to "go test".
Arguments after "-args" are passed to the test binary.

Example:
  $0 -run TestExample                        # Run only TestExample suite
  $0 --preview-only -args --preview=ALL      # Run only preview-affected tests
  $0 -args --kube-context my-context         # Pass kube-context to E2E framework
  $0 -run TestExample -args --no-color       # Combine both

Script Flags (passed before -args):
  --preview-only   Run only suites and tests affected by preview gates

Common E2E Flags (passed after -args):
  --e2e            Enable E2E tests (implied by this script)
  --no-color       Disable colored output
  --kube-config    Path to kubeconfig file
  --kube-context   Kubernetes context to use
  --external-volume-class  ExternalVolumeClass to use for external volume tests (default: csi-nfs)
  --preview        Preview gates the cluster was installed with ("ALL" for all)

Common Go Test Flags (passed before -args):
  -run <regexp>    Run only tests matching regexp
  -v               Verbose output
  -count n         Run tests n times
  -p n             Test package concurrency (default: \$E2E_PARALLELISM, or 4)
  -parallel n      Parallel tests per package (default: \$E2E_TEST_PARALLELISM, or 8)
  -timeout d       Per-binary timeout (default: \$E2E_TIMEOUT, or 30m)

Passing -p, -parallel or -timeout explicitly overrides the default for that flag.

Environment Variables:
  E2E_PARALLELISM  Default for -p (default: 4)
  E2E_TEST_PARALLELISM  Default for -parallel (default: 8)
  E2E_TIMEOUT      Default for -timeout (default: 30m)

See "go help testflag" for more Go test flags.
EOF
}

target_paths=("./internal/e2e/suites/...")
has_target_path=false

if [[ "$#" -gt 0 ]]; then
    if [[ "$1" == "-h" || "$1" == "--help" ]]; then
        show_help
        exit 0
    fi

    if [[ "$1" == "./internal/e2e"* || "$1" == "internal/e2e"* ]]; then
        target_paths=("$1")
        has_target_path=true
        shift
    elif [[ "$1" == -* ]]; then
        # It's a flag, keep default target_paths, don't shift
        :
    else
        echo "Error: Invalid target path '$1'." >&2
        echo "The first argument must be a valid E2E path starting with './internal/e2e' or a flag starting with '-'." >&2
        echo "Use '$0 -h' for help." >&2
        exit 1
    fi
fi

go_test_args=()
e2e_args=()
found_args_sep=false
preview_only=false
has_p_flag=false
has_parallel_flag=false
has_timeout_flag=false
has_run_flag=false

for arg in "$@"; do
    if [[ "$arg" == "-h" || "$arg" == "--help" ]]; then
        show_help
        exit 0
    fi
    if [[ "$arg" == "-args" ]]; then
        found_args_sep=true
        continue
    fi

    if [[ "$found_args_sep" == "true" ]]; then
        if [[ "$arg" == "--preview-only" || "$arg" == "-preview-only" ]]; then
            echo "Error: --preview-only must be passed before -args." >&2
            exit 1
        fi
        e2e_args+=("$arg")
    else
        if [[ "$arg" == "--preview-only" || "$arg" == "-preview-only" ]]; then
            preview_only=true
            continue
        fi
        # Both spellings: go's flag package accepts -flag, --flag, and either with =value.
        case "$arg" in
            -p|-p=*|--p|--p=*) has_p_flag=true ;;
            -parallel|-parallel=*|--parallel|--parallel=*) has_parallel_flag=true ;;
            -timeout|-timeout=*|--timeout|--timeout=*) has_timeout_flag=true ;;
            -run|-run=*|--run|--run=*) has_run_flag=true ;;
        esac
        go_test_args+=("$arg")
    fi
done

extra_e2e_args=()
if [[ -n "${KUBECTL_CONTEXT:-}" ]]; then
    extra_e2e_args+=("--kube-context" "${KUBECTL_CONTEXT}")
fi

# Pin the bounds go test would otherwise infer from the machine.
#
# -p: the system default is GOMAXPROCS causing the suite concurrency to track the
# runner's CPU count rather than what the cluster can absorb, in this case a single
# node Kind cluster. Explicitly setting this to E2E_PARALLELISM (default 4) avoids
# overshooting the cluster's capacity.
#
# -parallel: also defaults to GOMAXPROCS, but these tests mostly just wait on
# the cluster.
#
# -timeout: Go's default, when no value is provided, is 10m. TemplateReadyTimeout
# for the micro-VM class (internal/e2e/sandbox.go) is also 10 minutes. Any E2E
# test that times out waiting for the template will actually be killed by the global
# suite timeout instead, which skips t.Cleanup, potentially leaking resources.
# Explicitly setting the E2E_TIMEOUT (default 30m) here avoids this suite-level and
# test-level timeout conflict.
default_go_test_args=()
if [[ "${has_p_flag}" == "false" ]]; then
    default_go_test_args+=("-p" "${E2E_PARALLELISM:-4}")
fi
if [[ "${has_parallel_flag}" == "false" ]]; then
    default_go_test_args+=("-parallel" "${E2E_TEST_PARALLELISM:-8}")
fi
if [[ "${has_timeout_flag}" == "false" ]]; then
    default_go_test_args+=("-timeout" "${E2E_TIMEOUT:-30m}")
fi
if [[ "${preview_only}" == "true" ]]; then
    if [[ "${has_target_path}" == "true" || "${has_run_flag}" == "true" ]]; then
        echo "Error: --preview-only cannot be combined with a target path or -run." >&2
        exit 1
    fi
    target_paths=("${preview_target_paths[@]}")
    default_go_test_args+=("-run" "^($(join_by '|' "${preview_tests[@]}"))$")
fi

# Assembled once so the two execution paths below cannot drift apart.
test_argv=("${target_paths[@]}")
test_argv+=(${default_go_test_args[@]+"${default_go_test_args[@]}"})
test_argv+=(${go_test_args[@]+"${go_test_args[@]}"})
test_argv+=(-args --e2e)
test_argv+=(${extra_e2e_args[@]+"${extra_e2e_args[@]}"})
test_argv+=(${e2e_args[@]+"${e2e_args[@]}"})

# CI requires a JUnit file: it checks that every test run reported tests, and a
# run without one cannot be checked. Optional locally, where this stays a plain
# `go test`.
if [[ -z "${E2E_JUNIT_FILE:-}" && "${CI:-}" == "true" ]]; then
    echo "run-e2e.sh: E2E_JUNIT_FILE must be set when CI=true." >&2
    echo "  Set it to a path unique to this run, e.g." >&2
    echo "    E2E_JUNIT_FILE=\"\${ARTIFACTS}/e2e-gvisor.xml\"" >&2
    echo "  CI verifies each run reported at least one test; a run that writes" >&2
    echo "  no JUnit file cannot be verified." >&2
    exit 1
fi

# Build and publish the shared fixture and worker images once so the per-suite
# test binaries rewrite ko:// references without invoking ko per test. Direct
# `go test` runs without E2E_KO_IMAGES fall back to resolving once per binary.
if [[ -n "${KO_DOCKER_REPO:-}" && -z "${E2E_KO_IMAGES:-}" && ( "${target_paths[0]:-}" == "./internal/e2e/suites"* || "${target_paths[0]:-}" == "internal/e2e/suites"* ) ]]; then
    worker_pkg="go.ate.dev/substrate/cmd/ateworker-gvisor"
    if [[ "${E2E_SANDBOX_CLASS:-}" == "microvm" ]]; then
        worker_pkg="go.ate.dev/substrate/cmd/ateworker-microvm"
    fi
    default_images=""
    default_images="$(KO_CONFIG_PATH="${ROOT}" "${ROOT}/hack/run-tool.sh" ko resolve -f - <<EOF
${worker_pkg}: ko://${worker_pkg}
go.ate.dev/substrate/internal/e2e/fixtures/probe: ko://go.ate.dev/substrate/internal/e2e/fixtures/probe
go.ate.dev/substrate/internal/e2e/fixtures/testserver: ko://go.ate.dev/substrate/internal/e2e/fixtures/testserver
EOF
)"
    nonroot_images=""
    nonroot_images="$(KO_CONFIG_PATH="${ROOT}" "${ROOT}/hack/run-tool.sh" ko resolve --image-user nonroot:nonroot -f - <<'EOF'
"go.ate.dev/substrate/internal/e2e/fixtures/probe|nonroot:nonroot": ko://go.ate.dev/substrate/internal/e2e/fixtures/probe
"go.ate.dev/substrate/internal/e2e/fixtures/probe/nonroot|nonroot:nonroot": ko://go.ate.dev/substrate/internal/e2e/fixtures/probe/nonroot
EOF
)"
    root_images=""
    root_images="$(KO_CONFIG_PATH="${ROOT}" "${ROOT}/hack/run-tool.sh" ko resolve --image-user 0 -f - <<'EOF'
"go.ate.dev/substrate/internal/e2e/fixtures/probe/nonroot|0": ko://go.ate.dev/substrate/internal/e2e/fixtures/probe/nonroot
EOF
)"
    export E2E_KO_IMAGES="${default_images}"$'\n---\n'"${nonroot_images}"$'\n---\n'"${root_images}"
fi

# E2E_JUNIT_FILE opts into a machine-readable record of the run: the XML for
# report consumers, the JSON event stream for failure analysis. Unset, this is a
# plain go test and gotestsum is never built, so a local run needs no toolchain
# beyond go itself.
# NOTE: -v is only for plain go test, with -json it replaces the
# -test.v=test2json that marks t.Error output in the JSON
if [[ -n "${E2E_JUNIT_FILE:-}" ]]; then
    mkdir -p "$(dirname "${E2E_JUNIT_FILE}")"
    # Claim the path before running, so a run killed part-way still owes a file
    # that `junittool verify` will report as missing. junittool rejects a path
    # another run already claimed, which would otherwise be overwritten.
    go -C "${ROOT}/tools/junittool" run . register "${E2E_JUNIT_FILE}"
    exec "${ROOT}/hack/run-tool.sh" gotestsum \
        --junitfile "${E2E_JUNIT_FILE}" \
        --jsonfile "${E2E_JUNIT_FILE%.xml}.json" \
        --format standard-verbose \
        -- "${test_argv[@]}"
fi

exec go test -v "${test_argv[@]}"

