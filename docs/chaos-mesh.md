# Optional Chaos Mesh installation

The [installer](../tools/kind_chaos.py) targets the disposable, single-node
[Kind lab](kind.md) on Linux amd64. Store startup, telemetry and no-fault
controls work independently of this installation. No command here enables
a namespace for injection or creates an experiment.

## Review the scope

| Item | Expected value |
|---|---|
| Cluster, context, node | `bfd-lab`, `kind-bfd-lab`, `bfd-lab-control-plane` |
| Helm release and namespace | `chaos-mesh` in `bfd-chaos` |
| Chart | [2.8.10](https://charts.chaos-mesh.org/chaos-mesh-2.8.10.tgz) from the [official index](https://charts.chaos-mesh.org/index.yaml) |
| Workloads | One controller replica and one privileged daemon on the Kind node |
| Runtime | containerd via the Kind node's `/run/containerd/containerd.sock` |
| Disabled workloads | Dashboard, DNS server and the chart's Prometheus |
| Cluster resources | 23 CRDs, four ClusterRoles and bindings, one mutating and two validating webhook configurations |

The chart defaults to `cr.chaos-mesh.dev`. The lab sets `images.registry` to
`ghcr.io` and pins both Linux amd64 images by digest. Preparation checks
the full image references, including the registry, in the Helm output.

**Use an isolated lab with trusted administrators only.** The
[values](../infra/chaos/values.yaml) grant cluster-wide controller access.
The daemon shares the node PID namespace and mounts the runtime socket
directory. The chart creates Dashboard RBAC and a service account even
with the Dashboard workload disabled. Keep unrelated workloads and users
off this cluster.

The [namespace filter](https://chaos-mesh.org/docs/configure-enabled-namespace/)
requires explicit opt-in via `chaos-mesh.org/inject=enabled`. Leave all
namespaces unannotated for installation. Verification rejects an enabled
namespace outside `bfd-store`. This filter cannot isolate tenants from a
privileged controller. The pinned [2.8.10 release](https://github.com/chaos-mesh/chaos-mesh/releases/tag/v2.8.10)
includes fixes for cross-namespace and physical machine authorization.
This procedure covers a fresh installation only. It refuses to adopt
existing CRDs or upgrade an earlier release.

## Inspect without Kubernetes

From the repository root, preview the expected context, scope, chart
checksum and image digests without contacting Docker or Kubernetes.

```sh
python3 -B tools/kind_chaos.py plan
python3 -B tests/test_kind_chaos.py -v
```

With the [pinned clients](platform.md) installed, download and render
the verified chart locally. This step never uses a live Kubernetes API.

```sh
python3 -B tools/kind_chaos.py prepare
```

For offline preparation, use `prepare --from-file /path/to/chaos-mesh-2.8.10.tgz`.
The [artifact checks](../tools/chaos_chart.py) verify the archive against
SHA-256 `c0662f5bb277e6b77049486b500fd0ea5017637af5641738ffc108b0c6972028`
before Helm reads it. Only verified bytes are published under the ignored
`build/charts/` directory. A corrupt cache stops preparation. Preserve the
unexpected file for inspection outside the cache before retrying.

The template check uses the pinned Kubernetes version and includes CRDs.
It compares the CRD names and both workload images, pinned to Linux amd64
manifests. The report lists resource counts. Raw rendered output can contain
generated TLS keys, so keep it out of logs and version control.
The node will need access to GHCR for installation unless the exact images
are already available to its runtime.

## Inspect the live destination

Use a clean committed checkout, the original Linux account and an idle
lab. The example uses Docker context `default`. Substitute the verified
local context used at bootstrap. Install before creating any load Job
namespaces. A lab with retained trials or a partial installation requires
separate review. Preserve existing trial archives.

```sh
python3 -B tools/kind_chaos.py preflight --context default
```

Preflight obtains the existing lab lock, checks host resources, Docker
identity, private kubeconfig, loopback API, single node and store namespace
UID. It checks idle Jobs, namespace opt-ins, existing Chaos Mesh resources
and unrelated pods outside the system and local storage namespaces. It
creates no Kubernetes objects. Review the printed plan, especially the
Docker and Kubernetes contexts, revision and privileges.

## Install only after approval

After authorization for the reviewed lab, set `PLAN_SHA256` to the
printed `plan_sha256`. The digest binds that plan to the destination and
revision. It does not grant authorization. Keep the terminal open.

```sh
python3 -B tools/kind_chaos.py install --context default --confirm "$PLAN_SHA256"
```

The installer repeats preflight under the lock and refuses a changed plan.
It uses only `helm install` with the explicit private kubeconfig, fixed
context, pinned chart and values, and a five-minute Helm wait. There is
no upgrade, adoption or automatic deletion on failure. If interrupted,
preserve the state and inspect the release before any further action.

## Verify the release

Installation performs these checks automatically. Repeat them read-only
with the following command.

```sh
python3 -B tools/kind_chaos.py verify --context default
```

Require a deployed 2.8.10 release, all expected CRDs established, both
network APIs served at `v1alpha1`, one available controller, and one
ready daemon. Check the owner chains, node placement, namespace filter,
socket mount, desired images and running image IDs. Require zero
`NetworkChaos` objects across all namespaces. A pod may retain an
[empty, synchronized PodNetworkChaos](delay-session.md#verify-removal).
The report counts these objects even when they have no rules.
A discovery error blocks acceptance. Retain the output, including pod UIDs
and restart counts. Passing this check establishes installation health
only. A later fault trial needs its own authorization and recovery checks.

## Remove the release deliberately

Stop other lab users and keep them stopped throughout removal. Back up
trial evidence and required store data. Follow the [upstream removal
guidance](https://chaos-mesh.org/docs/uninstallation/). First run the
verification above. If it fails, or an experiment or schedule still exists,
stop and resolve that state before removing the controller.

Use this Bash block only with authorization to remove the verified release.
It rechecks ownership, uses the dedicated kubeconfig and leaves other
Helm releases alone.

```sh
(
  set -eu
  python3 -B tools/kind_chaos.py verify --context default
  cfg="$HOME/.local/state/bayesian-fault-discovery/bfd-lab/bfd-lab.kubeconfig"
  helm=(env -i HOME="$HOME" PATH="$PATH" build/toolchain/linux-amd64/helm
        --kubeconfig "$cfg" --kube-context kind-bfd-lab --namespace bfd-chaos)
  "${helm[@]}" uninstall chaos-mesh --wait --timeout 5m
  "${helm[@]}" list
)
```

Confirm that the release is absent. Helm leaves CRDs and may leave the
namespace. The installer refuses to reuse those remnants. For a complete
reset of a disposable lab, use the separately confirmed [owned cluster
removal](kind.md#remove-an-owned-lab) only after preserving all data.
That operation removes the store and databases too. Avoid bulk CRD
deletion or forced finalizer changes.
