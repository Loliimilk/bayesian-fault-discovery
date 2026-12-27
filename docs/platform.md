# Kubernetes prerequisites

Run these commands from the repository root on Linux x86-64, including
Ubuntu in WSL 2. Use Python 3.10 or later and curl for online installation.
The [version manifest](../ops/versions.env) defines the reference setup.
The store can still run independently in Compose.

## Install the clients

```sh
python3 -B tools/toolchain.py
python3 -B tools/check_platform.py tools
```

The installer downloads HTTPS releases into a temporary directory,
checks SHA-256 before extraction and verifies all three executables
before running any version command. It publishes the verified directory
as `build/toolchain/linux-amd64`. This path is ignored by Git. The
checks use these binaries directly. No administrator access, PATH change
or system-wide installation is needed.

For offline setup, put the three release files below in one directory
and run `python3 -B tools/toolchain.py --from-dir /path/to/releases`.
Keep the original file names. Running the installer again verifies the
existing directory without downloading or replacing anything. If it
fails verification, inspect the reported mismatch and move that directory
aside before reinstalling.

| Client | Release file | Published checksum |
|---|---|---|
| kind v0.33.0 | `kind-linux-amd64` | [SHA-256](https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64.sha256sum) |
| kubectl v1.37.0 | `kubectl` | [SHA-256](https://dl.k8s.io/release/v1.37.0/bin/linux/amd64/kubectl.sha256) |
| Helm v4.3.2 | `helm-v4.3.2-linux-amd64.tar.gz` | [SHA-256](https://get.helm.sh/helm-v4.3.2-linux-amd64.tar.gz.sha256sum) |

The extra Helm hash covers the executable extracted from the verified
archive. The Kubernetes v1.37.0 node image uses the index digest from the
[kind release](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0).
The installer does not pull the image or install Docker.

## Check the host and Docker

```sh
python3 -B tools/check_platform.py host
python3 -B tools/check_platform.py engine --context default
```

Each check runs independently. Exit code 0 means the selected check
passed. Stop on any failure. Running a check never starts a daemon,
switches a context or changes WSL settings.

1. Close the store stack and check `host` before starting Docker. Repeat
   with the intended engine running. Each check takes nine samples about
   one second apart and uses the minimum for each resource.
2. On native Linux, require at least 2 GiB available memory and synchronized
   time reported by `timedatectl`. On WSL, require 2 GiB available in
   Windows and 1.5 GiB available in Linux. Windows interop and
   `powershell.exe` are required. WSL memory is a preliminary screen.
   A separate Docker VM may have a different memory budget.
3. Keep at least 2 GiB free on the Linux root, workspace and, under WSL,
   Windows system drive. Allow additional room for downloads, extraction
   and images. Check the actual Docker backing drive separately if it
   lives elsewhere. Repeat the [resource check](footprint.md) before
   deployment to confirm engine headroom under load.
4. Supply the intended active Docker context explicitly. Replace `default`
   only if your local context has another name. Leave `DOCKER_HOST` unset.
   The check requires a Unix socket and Docker **server** 29.9.2 on
   linux/amd64. Use one engine throughout.

The WSL check compares the Windows clock with Linux. The engine check
compares Docker time with Linux. Each comparison bounds the difference
using both ends of the local request interval. A bound above five seconds
or a local clock jump fails the check. A slow call can also fail. Relative
agreement alone cannot establish UTC accuracy. The time and resource limits
are local screening rules, not Kubernetes capacity guarantees.

## Check an existing cluster

After [creating the lab](kind.md), check its API and node separately.
Use only the private kubeconfig generated for this cluster.

```sh
python3 -B tools/check_platform.py cluster --kubeconfig \
  "$HOME/.local/state/bayesian-fault-discovery/bfd-lab/bfd-lab.kubeconfig"
```

Every kubectl command specifies the supplied file and `kind-bfd-lab`
context. Before querying the API, the check inspects the selected
configuration for a loopback HTTPS endpoint, embedded CA and client
credentials, and no configured proxy. It then reads the API version and
node list. Expect Kubernetes and kubelet v1.37.0, one Ready linux/amd64
node named `bfd-lab-control-plane`, no pending deletion and no cordon.
This checks node status only. For workload readiness, run the
[full admission check](readiness.md) after installing the store and Prometheus.
