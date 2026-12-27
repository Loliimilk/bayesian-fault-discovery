# Single-node Kind lab

This step prepares Kubernetes and an empty application namespace.
The [PostgreSQL installer](kind-databases.md) is a separate step.
Verify the empty cluster before adding workloads.

| Resource | Value |
|---|---|
| Kind cluster | `bfd-lab` |
| Kubernetes context | `kind-bfd-lab` |
| Node | `bfd-lab-control-plane` |
| Application namespace | `bfd-store` |
| API endpoint | IPv4 loopback on a dynamically assigned port |
| Node image | `KIND_NODE_IMAGE` in the [version manifest](../ops/versions.env) |

The [Kind configuration](../infra/kind/cluster.yaml) specifies one
control plane and no additional host ports. Like other local Kind labs,
this node runs as a privileged Docker container and can share the
default `kind` bridge with other clusters. The separate context, state
and namespace prevent accidental cross-project operations. Use a
dedicated engine if network or security isolation is required.

## Before creation

Use Bash in Linux or Ubuntu on WSL with the same non-root Linux account
throughout. Keep your Linux home private and outside the checkout.
Complete the [platform checks](platform.md) and repeat the
[resource check](footprint.md) on the deployment machine. Stop the store
stack before provisioning. Allow space for the node image and container
on the Docker backing drive beyond the free-space floor.

Use one local Docker engine. Confirm its intended active context with
`docker context show`. The examples assume `default`. Replace it with
your verified local context if necessary. Leave `DOCKER_HOST` and
`KIND_EXPERIMENTAL_DOCKER_NETWORK` unset.

## Create and verify

Run from the repository root.

```sh
bash ops/bootstrap-kind.sh up --context default
bash ops/bootstrap-kind.sh status --context default
```

The first command checks clients, host resources, clocks and the engine
before provisioning. Kind uses the pinned image and waits up to 180 seconds
for node readiness after setup. Downloads and startup take additional
time. The bootstrap checks the API, node and image before creating
`bfd-store`. It never deploys application workloads.

The private directory `$HOME/.local/state/bayesian-fault-discovery/bfd-lab`
holds the kubeconfig, an ownership record and a lock. Treat the kubeconfig
as an administrator credential. Keep the checkout in place while the lab
exists. One lab is supported per account and engine. Never copy the
ownership record to another checkout.

## Check repeatability

Run the following in a Bash subshell. A successful check shows one Ready
node with the same UID before and after the second `up`. The bootstrap
also checks the container ID and the identity of the namespace.

```sh
(
  set -eu
  cfg="$HOME/.local/state/bayesian-fault-discovery/bfd-lab/bfd-lab.kubeconfig"
  k=(build/toolchain/linux-amd64/kubectl --kubeconfig "$cfg" --context kind-bfd-lab)
  "${k[@]}" get nodes
  "${k[@]}" get namespace bfd-store
  before=$("${k[@]}" get node bfd-lab-control-plane -o jsonpath='{.metadata.uid}')
  bash ops/bootstrap-kind.sh up --context default
  after=$("${k[@]}" get node bfd-lab-control-plane -o jsonpath='{.metadata.uid}')
  test -n "$before" && test "$before" = "$after" || exit 1
  printf 'Unchanged node UID %s\n' "$after"
)
```

No context switch is needed. The bootstrap sets `KUBECONFIG` and
`DOCKER_CONTEXT` only in its own process. The subshell uses explicit
flags, so leaving it returns to the original shell configuration.
Use `-n bfd-store` for future application commands. Never merge the
lab credentials into the default kubeconfig.

## Remove an owned lab

This command destroys the cluster and all data inside its node. Save
anything needed first. Run it from the original checkout only when
you intend to remove the lab.

```sh
bash ops/bootstrap-kind.sh delete --context default --confirm bfd-lab
```

The command checks the recorded engine, checkout, specification, image,
container, private configuration, node readiness and namespace UID.
It repeats the container lookup before calling Kind with the explicit
name and kubeconfig. After removal it checks that the node is absent
before clearing the ownership record. It never prunes Docker or deletes
other clusters.

## If a check fails

- For low memory or disk space, stop and recheck the platform on a suitable host.
- A matching name alone cannot establish ownership. An unexpected context,
  a replaced node, a changed config or an incomplete record stops the operation.
- On failed provisioning, Kind retains the node for diagnosis. Inspect
  `docker --context default ps -a --filter label=io.x-k8s.kind.cluster=bfd-lab`
  and the private directory before any recovery. A stopped or partially
  created lab requires manual review. Do not remove ownership checks,
  delete the record or retry with a different context to force adoption.
- Offline tests cover the decisions with simulated Docker and Kubernetes
  responses. Run the node and repeatability checks above on the target
  machine before deploying databases.

See the [Kind configuration reference](https://kind.sigs.k8s.io/docs/user/configuration/)
and [Kind quick start](https://kind.sigs.k8s.io/docs/user/quick-start/) for upstream behavior.
