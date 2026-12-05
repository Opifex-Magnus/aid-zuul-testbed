# CI on two hosts, stage 1 (#2623)

*A design. Merging it changes no manifest, host or job; the build issues #2624, #2625, #2626 and #2627 carry it out,
each from merged main in a window the admin ([Who does what](../../deploy/thunderbox/build-farm.md#running-the-farm))
owns. The mini PC's memory budget is [`deploy/minipc/memory-budget.json`](../../deploy/minipc/memory-budget.json),
checked by `ci/minipc-memory-budget.test.mjs`.*

**Status (2026-12-04):** built. #2624 (the cluster), #2625 with #2627 (the control parts, the webhooks and the bots'
way to Zuul) and #2626 (the mini PC's slot, worker, copy and `dev/cold`) are done; step 4's proof, ThunderBox off on
purpose, is #2628's ([`deploy/minipc/ci/thunderbox-off.md`](../../deploy/minipc/ci/thunderbox-off.md)). Its run A,
ThunderBox's node stopped, passed on 2026-12-04: a check and a gate on the mini PC alone, the gate's image job waiting
for ThunderBox ([gate.md](gate.md#with-thunderbox-down)). Run B, the whole host off during ThunderBox's memory test,
passed the same day: a check and a gate on the mini PC alone, and the rejoin with no hand; its findings are #2854,
#2856 and #2861. ThunderBox's old server state and the copies step 2 left stay as the way back until the owner
decides their retirement (#2628).

**The decided shape** (the owner, 2026-12-01, #2596): **no failover.** The mini PC (GMKtec M6 Ultra: 6 cores / 12
threads, 32 GB, 512 GB NVMe, two 2.5 GbE, Ubuntu Server LTS on bare metal) permanently holds what CI can't run without:
the cluster's control plane, Zuul's scheduler, web, executor, database and ZooKeeper, the farm's scheduler, a copy of
the download store, one job slot and one farm runner. ThunderBox is capacity: the other job slots and runners, the
build cache, the release registry and the release VMs. ThunderBox down: CI continues degraded (one slot, cold cache,
releases wait). Mini PC down: CI stops, accepted (AID is on it too, #2615).

**Stage 2** (the owner, same day): a Linux VM on the Mac mini adds a third k3s server and a third ZooKeeper member, and
ThunderBox gets the matching members, so any one machine can be down; Zuul's database then needs replication. Stage 1
is built so that stage 2 adds members and rebuilds nothing ([Stage 2](#stage-2-what-it-adds)).

## 1. What runs where

| Part | Mini PC | ThunderBox | With ThunderBox down |
| --- | --- | --- | --- |
| k3s | the server (embedded etcd) and its kubelet | an agent | runs |
| Zuul | scheduler, web, launcher, executor, ZooKeeper, database, log server, metrics, the events broker | none | runs |
| Job slots | 1 (any pipeline's job, one at a time) | the others (today's 6) | 1 slot; image, staging and rehearse jobs wait |
| Build farm | scheduler, frontend, usage relay, one `dev` worker slot, the cold instance's storage | the cache (`storage-0`), two `dev` slots and the `main` slot, portal, Prometheus | check and gate build cold on the one slot; post waits |
| Download store | a read-only copy, kept in step | the store and its filler | closed: stored pins only |
| Registries | a pull-through mirror of `registry-node` | the release registry, `registry-node`, the scratch registry, the pusher | images already pulled; no publishing |
| Release VMs | none | staging, rehearsal, the farm lab | releases wait |
| Egress proxy | its own, same allowlist | its own | runs |
| GitHub's webhooks, Zuul's UI and logs | the Funnel node `zuul-hooks` and both forwarders | none | runs |
| Flake tracker | none | as today | its runs wait |

## 2. Every place that assumes one host today

Found by reading the manifests, scripts and runbooks at `bbdf6e3f4`. **Issue** names the build issue that fixes it.

### The cluster itself

| Assumption | Where | Two hosts | Issue |
| --- | --- | --- | --- |
| One k3s node, `ci-node`, in the container `ci-k3s-1` on ThunderBox, from `arc-on-nas`'s stack with ThunderBox's override; datastore SQLite on `ci/ci-node/server` | [ci-node.md](../../deploy/thunderbox/ci-node.md), [zuul.md](../../deploy/thunderbox/zuul.md), `deploy/zuul/README.md:4` ("one-node k3s cluster") | a server with embedded etcd on the mini PC; ThunderBox's container becomes an agent | #2624 |
| The cluster API at `172.31.250.10:6443`, the node's address on ThunderBox's Docker network `ci_runners` | `deploy/zuul/namespace/launcher-api.yaml:13-18`, `deploy/zuul/observability/admin.yaml:55`, egress in `deploy/build-farm/namespace/{usage,observability,github-jwks}.yaml`, asserted by `deploy/zuul/check.sh:196` | the mini PC's tailnet address, from one source ([Addresses](#addresses-one-source)) | #2624 |
| The farm trusts the cluster's service-account key: its JWKS is checked in | `deploy/build-farm/server/config/kubernetes-jwks.json`, `clients.libsonnet:330-341` | a new server with a new key locks every Zuul job out of the farm: carry the key over ([The cluster](#the-cluster)) | #2624 |
| Every admin command is `ssh thunderbox 'sudo docker exec -i ci-k3s-1 kubectl …'` | `deploy/build-farm/admin-kubectl.sh:12-14`, `deploy/ci/manifests.mjs:31-32`, `cache-report-bridge.py:12`, `cache-report.sh:32`, `wipe-cache.sh`, `revocation.sh:77`, `deploy/zuul/flake-tracker/backup.py:52`, `deploy/ci/heartbeat.json`, the runbooks | the host that runs the server; one variable, not a host name in each script | #2624 |
| Kubelet metrics and stats read from `172.31.250.10:10250`; the ClusterRole names `ci-node` | `deploy/build-farm/server/usage/server.mjs:215`, `usage/disk.mjs:45`, `observability/config/prometheus.yaml:34`, `namespace/observability.yaml:26` | read each node through the API's node proxy (`/api/v1/nodes/<node>/proxy/…`), for every node; `server.mjs:225` throws when it finds no runner samples | #2624 |
| The node budget and scratch budget are one node's | `deploy/zuul/node-allocation.json` (18048 MiB, 9 CPUs), `node-budget.mjs:7,89`, `scratch-budget.mjs:131-132` (throws "expected the single CI node"), `scratch-allocation.json`, `deploy/build-farm/check.sh:336-344` | one allocation per node, each checked against the pods that may land on it | #2624 |

### Storage

No PV and no pod that mounts a host path has a node affinity or selector today: on two nodes each would mount that
path on whichever node it lands.

| Data | Host path in the node | ThunderBox dataset | Two hosts | Issue |
| --- | --- | --- | --- | --- |
| ZooKeeper | `/var/lib/zuul-state/zookeeper/data` (`deploy/zuul/namespace/state-volumes.yaml:40-43`) | `ci/docker/zuul/zookeeper` | copied to the mini PC; the pod placed there | #2625 |
| Zuul's database | `/var/lib/zuul-state/db/data` (`state-volumes.yaml:61-63`) | `ci/docker/zuul/db` | the same | #2625 |
| Build logs: the executor writes them, the log server reads them | `/var/lib/zuul-logs/logs` (`executor/executor.yaml:136`, `namespace/logs.yaml:25-26`; `check.sh:495-508` holds them equal) | `ci/zuul-logs`, 20 GiB | both pods on the mini PC, the logs on its pool | #2625 |
| The download store, read-only for every job namespace, read-write for the filler | `/var/lib/zuul-downloads` (`node/downloads.yaml:12` and its three siblings), `/var/lib/zuul-downloads-rw` (`downloads/store.yaml:15`) | `ci/zuul-downloads` | each node mounts its own copy at the same path; the filler stays with the store on ThunderBox | #2626 |
| The farm's cache, 150 GiB | `/var/lib/build-farm-cache/storage` (`deploy/build-farm/namespace/cache-volume.yaml:133-156`), also mounted by the portal (`observability/portal.yaml:25-31`) | `ci/build-farm-cache` | stays; `storage-0` and the portal placed on ThunderBox | #2624 |
| The farm's usage records (SQLite), and the usage relay that sits in front of the scheduler (`frontend.jsonnet:273-279`) | `/var/lib/build-farm-usage` (`namespace/usage.yaml:173-193`) | `ci/build-farm-usage` | the relay is on the build path, so it moves to the mini PC with its records | #2625 |
| The flake tracker | `local-path` claim on the node's k3s dataset (`flake-tracker/render.mjs:36`); its backup needs the path under `/var/lib/rancher/k3s/storage/` (`backup.py:62`) | `ci/ci-node/k3s` | stays; placed on ThunderBox | #2624 |
| etcd, kubelet scratch, images | k3s's own | `ci/ci-node/{server,kubelet,agent}` | the mini PC has its own three; ThunderBox's agent keeps `kubelet` and `agent` | #2624 |
| Backups: hourly snapshots of `ci/docker/zuul`, replicated to `bulk`; project keys exported to `ci/docker/ci/secrets` | [zuul.md](../../deploy/thunderbox/zuul.md) | ThunderBox only | the mini PC's CI state gets snapshots there and replication to ThunderBox, with AID's (#2622) | #2625 |

### Placement and the launcher

| Assumption | Where | Two hosts | Issue |
| --- | --- | --- | --- |
| No `nodeSelector`, affinity, toleration or PriorityClass in any Zuul or farm manifest | grep over `deploy/zuul`, `deploy/build-farm` (tests aside) | placement by labels ([Placement](#placement)) | #2624 |
| Job pods go wherever the scheduler puts them; the four `PodTemplate/job-node`s set no placement | `deploy/zuul/{node,gate-node,gate-compute-node,post-node}/job-node.yaml` | a per-node job-slot count ([Job slots](#job-slots)) | #2626 |
| Memory admission reads `/proc/meminfo` of the launcher's own host (on since `b956b3a10`: `deploy/zuul/server/launcher/admission.json`) | `deploy/zuul/server/launcher/bounded.py:51-52,77-125`, [memory-admission.md](memory-admission.md) | it would admit ThunderBox's jobs by the mini PC's memory; it must count each node's own before a second node takes jobs, or be switched off for that time (deleting its generator entry) | #2626 |
| One launcher process keeps the waiting order | `launcher.yaml:12-16` | unchanged: it runs on the mini PC | none |
| The executor's `egress-not-host` excludes `172.31.250.0/24`, `10.42.0.0/32`, `10.42.0.1/32`: one host's network and node 1's pod gateway | `deploy/zuul/executor/networkpolicy.yaml:39-41` | also both hosts' tailnet addresses and every node's pod gateway (the second node's pod range is `10.42.1.0/24`) | #2624 |

### Addresses, routes and registries

Every fixed address is on ThunderBox's `ci_runners` (`172.31.250.0/24`), which exists only there: node `.10`, the API forwarder `.11`, proxy
`.2`, the farm's forwarder `.12`, the webhook forwarder `.13`, the events broker `.14`, the UI forwarder `.15`, the
host's gateway `.1`.

| Assumption | Where | Two hosts | Issue |
| --- | --- | --- | --- |
| Egress proxy `172.31.250.2:3128`, in every Zuul service's environment and every job namespace's egress | `deploy/zuul/server/{scheduler,web,launcher}.yaml`, `executor.yaml:54-57`, each `networkpolicy.yaml`, the filler's proxy Secret, `github-jwks.jsonnet:9` | each host runs its own proxy at the same address on its own `ci_runners` ([Each host's CI stack](#each-hosts-ci-stack-outside-k3s)) | #2624 |
| `thunderbox-registry.internal` exists only in the node's `registries.yaml`, mirrored to `172.31.250.1:5002` (`registry-node`) and `172.31.250.10:30500` | `deploy/thunderbox/build-farm.md:1301-1330`; worker, usage, Zuul node and flake tracker images | the mini PC's node gets its own `registries.yaml`, pointing at a pull-through mirror on its own `172.31.250.1:5002` | #2624 |
| The release registry `172.31.250.1:5002` for post's publish | `post-node/networkpolicy.yaml:66`, `ci/zuul/publish/job-env.sh:53` | post pods that publish are placed on ThunderBox, as image jobs | #2626 |
| NodePorts `web-hooks` 30900, `logs` 30901, farm 30980, portal 30981, Prometheus 30990, all `externalTrafficPolicy: Local` | `server/web.yaml:139-144`, `server/logs.yaml:85-90`, `build-farm/server/frontend.yaml:95-112`, … | `Local` answers only on the pod's node: each forwarder runs on the host of its pod | #2625, #2627 |
| GitHub → Funnel `zuul-hooks` → `ci-zuul-forward-1` (`.13`) → `172.31.250.10:30900`; the policy admits only `.13` | [github.md](../../deploy/zuul/github.md), "Webhooks"; `namespace/networkpolicy.yaml:73` | the Funnel node and the forwarder move to the mini PC with `web`; same addresses there | #2627 |
| The UI forwarder `ci-zuul-ui` (`.15`) on `aid-apps`, AID's network, for Zuul's UI, the logs, Gatus and the `zuul-reports` app | [web.md](../../deploy/zuul/web.md) | on the host that runs AID (the mini PC after #2615) | #2627 |
| Boxes and tenants reach the API as `k3s-api:6443` through the forwarder `.11` → `172.31.250.10:6443` (arc-on-nas's `api-forward.yml`, copied by hand; missed in this inventory until #2624's window) | the boxes' devinfra kubeconfig; ThunderBox's `ci/README.md`, "Host-only files in arc-on-nas" | the forwarder stays on ThunderBox (`aid-apps` is there until #2615) and reaches the mini PC's API through a relay in the host's network, over the host's Tailscale (ThunderBox's `ci/api-forward.yml`) | #2626 |
| Boxes reach the farm as `build-farm:8980` through the forwarder `.12` → `172.31.250.10:30980`; the Mac through `thunderbox.<tailnet>:8980` | `.bazelrc` `common:remote`, `common:mac-remote`; `deploy/build-farm/README.md:457-458` | the forwarder on the frontend's host; the Mac's name the mini PC's; the frontend's certificate reissued with it (`farm-tls.sh`) | #2625 |
| The events broker `172.31.250.14:8883` | `deploy/zuul/events/compose.yaml`, `zuul.conf:139-140` | on the mini PC with Zuul | #2625 |
| Host checks against ThunderBox's tailnet address `100.85.152.87`; checks naming `.10`, `.12` | `deploy/build-farm/host-check.sh:22-35`, `live-check.sh:69-76`, `check.sh:168-191,391` | per host | #2624 |

### The farm when ThunderBox is down

Zuul's nodes have no compiler and `--noremote_local_fallback` (`.bazelrc` `common:zuul`); the boxes have it too
(`build/farm/box.bazelrc:7`). A Buildbarn worker gets every input from the CAS, `storage-0` on ThunderBox. So a worker
on the mini PC can do nothing without ThunderBox: "builds run cold" needs a CAS on the mini PC
([The farm](#the-farm)). `deploy/thunderbox/build-farm.md:574-585` still says the boxes fall back; they don't.

## 3. The target layout

### The cluster

- **k3s in Docker on both hosts**, as `arc-on-nas`'s stack runs it today, not k3s from the host's systemd. Reason: every
  fixed address, bind and admin command above keeps its form, the memory cap is a container limit as on ThunderBox,
  and the `/dev/zfs` fix (#1384) carries over to the mini PC's ZFS pool. Both containers keep the name `ci-k3s-1`; the
  nodes are named `ci-minipc` and `ci-thunderbox` (today's `ci-node` goes with the old cluster).
- **The server on the mini PC starts with `--cluster-init`** (embedded etcd), its datastore on the mini PC's NVMe
  (`tank/ci/ci-node/server` on its pool; ThunderBox#31/#32 taught that the datastore needs fast disk). Stage 2 joins two more
  servers to it.
- **ThunderBox's container becomes an agent**: `K3S_URL=https://<mini PC>:6443`, the join token from AID's keychain
  (never in a file in the repository), its binds unchanged. Its old server state (`ci/ci-node/server`) stays untouched,
  with a snapshot, until #2628 passes: it is the way back.
- **Between the hosts: their Tailscale addresses** (the owner, 2026-12-03, #2624). Neither host has a fixed LAN
  address, nor will: each host's own Tailscale node (`tailscale0`; ThunderBox's host is on the tailnet itself, and so
  is the mini PC's, #2619) carries the cluster's traffic, `deploy/ci/hosts.json`'s `tailnet` addresses. This is never
  AID's Tailscale node, which carries AID's traffic alone.
  - Flannel's backend is `wireguard-native` (pod traffic between the hosts is encrypted; one UDP port), each node
    registered with `--node-external-ip`/`--flannel-external-ip` set to its tailnet address.
  - **The MTU:** flannel's WireGuard runs inside Tailscale's, whose interface has an MTU of 1280. Each node's stack
    interface takes that MTU (`node-net.sh`), so flannel-wg is 1200 and each encrypted packet fits one Tailscale
    packet, never fragmented on `tailscale0`.
  - The k3s containers publish only the server's 6443/tcp and each node's WireGuard port, on the tailnet address. In
    each container a fence lets in only those two ports, from the other host or, since the host's Tailscale
    masquerades what it forwards, from the outside bridge's gateway (#2624's `node-net.sh`). The tailnet policy must
    let the two hosts reach those ports of each other (today's member grant does): the mini PC's 6443/tcp and both hosts' 51820/udp; and, while the
    UI forwarder stays on ThunderBox (below), the mini PC's 30900/tcp and 30901/tcp, the relay's, to ThunderBox.
  - Docker binds the ports to an address `tailscale0` must already have, so on each host Tailscale comes up before
    the k3s container starts.
  - The API server reaches ThunderBox's kubelet through k3s's agent tunnel (its default `egress-selector-mode`), so
    no kubelet port is published.
  - k3s in Docker behind published ports is the less common setup, so #2624 first proves it with two throwaway k3s
    containers, one on each host, before the window. It passed on the LAN addresses (2026-12-03) and runs again on
    the tailnet's, with a full-size transfer and the flannel-wg MTU among its checks.
- **Both nodes report the internal address `172.31.250.10`**, since each container is `.10` on its own `ci_runners`.
  The API server reaches each kubelet through that node's own agent tunnel, where `.10` is that node, so `logs`,
  `exec`, port-forwards and the node-proxy reads should work; the throwaway pair proves all four on both nodes. If they
  don't, ThunderBox's agent takes `.11`, and the few ThunderBox-side users of `.10` that stay (`registry-node`'s second
  mirror `.10:30500`, the release VMs' forwarders) move with it.
- **The service-account key carries over.** Before the server's first start the admin places the old server's
  `server/tls/service.key` in the new one's data, so tokens keep their issuer and key, the checked-in
  `kubernetes-jwks.json` stays valid, and the way back accepts the same tokens. The key goes host to host over SSH and
  never through the repository or a chat. If it is not carried over, the change that switches must replace
  `kubernetes-jwks.json` with the new cluster's in the same apply.
- **Admin access:** `ssh <server host> 'sudo docker exec -i ci-k3s-1 kubectl …'`. The host is one variable
  (`CI_ADMIN_HOST`, default the mini PC's SSH name), read by `admin-kubectl.sh`, `manifests.mjs` and the other scripts
  above; the runbooks say it once.

#### Addresses: one source

The values that differ by host (the API address, both tailnet addresses, both nodes' pod gateways) live in one file,
`deploy/ci/hosts.json`; the manifests that need them (`launcher-api.yaml`, the API egress rules, the executor's
`egress-not-host`, the API server's service-proxy source in `web-api-proxy` (#2802), the host checks) are rendered from it, and a test holds them to it. The addresses on `ci_runners`
stay the same on both hosts ([below](#each-hosts-ci-stack-outside-k3s)), so the many manifests that name `.2`, `.12`,
`.13`, `.15` and `.1:5002` stay as they are.

### Placement

Two node labels, set by the admin, never by a workload:

- **`aid.ci/control=true`**: the one node that holds CI's single-copy control parts and their data. Stage 1: the mini PC.
- **`aid.ci/capacity=true`**: the node that holds the farm's cache, the release machinery and the bulk of the slots.
  Stage 1: ThunderBox.

The mini PC's node also carries the taint **`aid.ci/control=true:NoSchedule`**, so a workload this design does not
name for it (the `arc-*` host namespaces, which ThunderBox's repository owns, or anything new) never lands there; the
workloads below that may run there tolerate it.

Every pod that mounts a host path, and every control part, carries a `nodeSelector` on one of the labels; a check
(`deploy/zuul/check.sh` and `deploy/build-farm/check.sh`) fails a rendered workload that mounts a `hostPath` or a claim
bound to one without it. The selectors and tolerations are pod-template fields, so they change with a rollout; the PVs
are not edited (their `nodeAffinity` is immutable).

| Placement | Workloads |
| --- | --- |
| `aid.ci/control`, tolerating the taint | Zuul's scheduler, web, launcher, executor, ZooKeeper, database, log server, metrics, observer; the farm's scheduler, frontend, usage relay, cold-instance storage, `worker-dev-minipc`; k3s's CoreDNS and local-path provisioner (cluster DNS must not go down with ThunderBox: k3s's packaged manifests are replaced by ours with these fields, `deploy/ci/k3s-system`) |
| `aid.ci/capacity` | k3s's metrics server, reading ThunderBox's node alone (it reaches one kubelet, its own node's: `deploy/ci/k3s-system/README.md`); the farm's `storage-0`, `worker-dev` (the HPA's two), `worker-main`, portal, Prometheus, key refresh; the download filler; the flake tracker; the staging forwarder |
| no selector, kept off the mini PC by the taint | the `arc-*` host namespaces (scratch registry, pusher, image checks, janitors) |
| no selector, tolerating the taint: the job-slot count decides | job pods of `zuul-nodes`, `zuul-gate`, `zuul-gate-compute`, `zuul-post`, except image and publishing jobs, which need ThunderBox's scratch registry and release registry and so carry `aid.ci/capacity` |

**Before the switch, the one node carries both labels and no taint**, so the selectors and tolerations can merge and
apply ahead of time and change nothing. A move is then a label moved after the data is in place, and its way back is
the label moved back.

#### Job slots

Each node advertises an extended resource `aid.ci/job-slot` (the admin patches the node's status: the mini PC 1,
ThunderBox 6, today's total), and every `job-node` template requests one. The namespaces' ResourceQuotas still cap each
pipeline across the cluster, so the totals do not grow; the mini PC's slot is placement, not new capacity. The launcher
counts free slots per node and waits in `START`, as it does on a quota rejection, instead of creating a pod that would
stay `Pending` past its launch timeout. Memory admission (on since `b956b3a10`) must count each node's own memory,
read from that node (a reader pod per node, or the kubelet's summary through the API's node proxy: #2626 chooses and
tests it), never the launcher's; until it does, it is switched off before the second node takes a job. On the mini PC
the host's `MemAvailable` is not the bound: CI there is held by `ci-k3s-1`'s memory limit, which `/proc/meminfo`
inside the container doesn't show, so the mini PC's figure is the smaller of the host's `MemAvailable` and the
container's `memory.max` − `memory.current`.

When ThunderBox goes down during a job, its pods are lost and the job is retried by Zuul; the retry waits for the mini
PC's slot. How fast the quota frees a pod on an unreachable node (its `unreachable` toleration, and a forced deletion
after a bound) is part of #2626 and is measured in #2628.

### Each host's CI stack outside k3s

Each host runs its own copy of the stack's helpers on its own `ci_runners` network, **with the same subnet and the same
addresses**: a pod on the mini PC that dials `172.31.250.2:3128` gets the mini PC's proxy, one on ThunderBox gets
ThunderBox's. Pod traffic between the hosts never uses these addresses (it goes through flannel), so the duplicate
subnet never meets itself.

| Address | Mini PC | ThunderBox |
| --- | --- | --- |
| `.1:5002` | a read-only pull-through mirror of ThunderBox's `registry-node`, reached over the tailnet; it keeps what it pulled when ThunderBox is down. #2634's mirror for AID ([`deploy/minipc/registry.md`](../../deploy/minipc/registry.md)) already caches the same storage, through ThunderBox's read side on the tailnet, and can be this one | `registry-node`, as today, also published read-only to the mini PC's address alone |
| `.2:3128` | the egress proxy, with ThunderBox#131's allowlist | the egress proxy |
| `.10` | `ci-k3s-1`, the server | `ci-k3s-1`, the agent |
| `.11` | none | the API forwarder (boxes' `k3s-api:6443`, Compose project `ci-api`), which since #2624 reaches the mini PC's API through the host's relay (ThunderBox's `ci/api-forward.yml`, #2626) |
| `.12` | the farm's forwarder (boxes' `build-farm:8980`, the Mac's `:8980`) | none |
| `.13` | the webhook forwarder, with the Funnel node `zuul-hooks` | none |
| `.14` | the events broker | none |
| `.15` | the UI forwarder on `aid-apps` | none |

The mini PC's stack is `arc-on-nas`'s compose with an override for the mini PC, kept in this repository under
`deploy/minipc/ci/` (ThunderBox's stays in its own repository). Where AID runs is #2615's; the UI forwarder follows it.
Until AID has moved, the UI forwarder stays on ThunderBox and reaches the mini PC's web and log NodePorts over the
tailnet, published to ThunderBox's address alone.

### State and storage on the mini PC

Under `tank/ci` (mounted at `/srv/ci`), the CI dataset of the pool `tank` that the bootstrap makes
([deploy/minipc/README.md](../../deploy/minipc/README.md), #2618), beside AID's `tank/aid`:

| Dataset | What | Quota |
| --- | --- | ---: |
| `tank/ci/ci-node/server` | etcd | 10 GiB |
| `tank/ci/ci-node/agent` | images and layers | 40 GiB |
| `tank/ci/ci-node/kubelet` | pod scratch: one job (at most 16 GiB), the worker (4.5 GiB), the control parts (about 6 GiB) | 40 GiB |
| `tank/ci/zuul/zookeeper` | ZooKeeper's data, 59 MB live today; snapshotted hourly and replicated to ThunderBox | 4 GiB, ThunderBox's and its PV's |
| `tank/ci/zuul/db` | Zuul's database, 40 MB live today; the same | 16 GiB, ThunderBox's and its PV's |
| `tank/ci/zuul-logs` | build logs | 20 GiB |
| `tank/ci/zuul-downloads` | the store's copy (1.8 GB today), read-only | 16 GiB |
| `tank/ci/build-farm-usage` | the usage records, copied from ThunderBox | 40 GiB, its PV's size there |
| `tank/ci/build-farm-cold` | the cold instance's CAS and AC | 32 GiB |

About 218 GiB in all, beside AID's 35–50 GB and its images (#2615), on a pool of about 430 GB. Docker's own images stay on `/`
(the bootstrap's layout); the cluster's are in `tank/ci/ci-node/agent`.

### The farm

- **Control on the mini PC:** the scheduler, the frontend and the usage relay (on the build path, so it is control).
  Workers reach them by Service names, which span both nodes. `storage-0` with the 150 GiB cache stays on ThunderBox.
- **One worker slot on the mini PC, of the `dev` tier.** The farm keeps its trust tiers apart (#1811,
  [deploy/build-farm/README.md](../../deploy/build-farm/README.md), "The workers"): pull requests and the gate build on
  `dev`, post on `main`, and a worker's certificate (`spiffe://build-farm/worker-<tier>`) lets it register for and write
  action results to its own tier alone. One slot can't serve both tiers without a provenance design of its own, so it
  serves one, and `dev` is the one CI needs with ThunderBox down: check and gate. So the third of `worker-dev`'s three
  slots runs on the mini PC as its own Deployment (`worker-dev-minipc`: the same image, limits and `worker-dev`
  identity, placed by `aid.ci/control`), the HPA's two stay on ThunderBox, and `worker-main` stays there too. The farm
  keeps three `dev` slots and one `main`. With ThunderBox down post has no worker; it publishes to ThunderBox's
  registries anyway, so it waits, as releases do.
- **The cold instance is `dev/cold`, a sub-instance of the `dev` tier.** A second, small Buildbarn storage on the mini
  PC (`storage-cold`, `storage-0`'s shape, 24 GiB CAS and 512 MiB AC on `tank/ci/build-farm-cold`). Every component that
  reads or writes the CAS for an instance demultiplexes by instance name, `dev/cold` to `storage-cold` and everything
  else to `storage-0`:
  - the frontend (client reads and uploads);
  - **the scheduler**, which reads each action's platform from the CAS (`scheduler.jsonnet`'s `chunkStorage` and
    `chunkMappingStorage`, which `topology.libsonnet` points at `storage-0` today): without it the scheduler could not
    enqueue a cold action with ThunderBox down;
  - the workers, which fetch inputs and upload outputs.

  `storage-cold`'s peer authorization admits the frontend, the scheduler and the workers, as `storage-0`'s does.
- **Tiers stay separate under `dev/cold`.** Workers register their tier's prefix, `dev` or `main`, exactly as today;
  Buildbarn matches an operation to the platform queue with the longest prefix of its instance name, so a `dev` worker
  (on either host) takes `dev/cold`'s operations and a `main` worker never does (the lab's new action proves the
  match on the farm's pinned bb-remote-execution). The authorization rules change from
  "the instance equals the worker's tier" to "the instance is the worker's tier, or `dev/cold` for `worker-dev`", an
  explicit list, not "anything under the tier": `worker-main` can't register for or write to `dev` or `dev/cold`, and
  `worker-dev` can't for `main`, `main/<anything>` or any other `dev/<name>`. The farm's client rules let the tokens
  that map to `dev` (`zuul-pr`, `zuul-gate`, the boxes) use `dev/cold`, and nothing else. There is no `main/cold`.
  #2626 adds negative vectors for each of these to the rules' tests (`service-auth.libsonnet`, `clients.libsonnet`).
- **Who picks.** Bazel can't change its instance during a build, so a `dev` job picks once, before Bazel starts. Its
  pre-run **writes a small blob unique to the job** (its build ID and a timestamp) to `dev` through the frontend, reads
  it back, and calls `ActionCache/GetActionResult` on its digest (expecting `NOT_FOUND`), each with a five-second
  deadline. Only a round trip through `storage-0` — both the direct CAS path and the `ActionCache` path through the
  usage relay (#2861) — passes: an empty-blob read
  doesn't, because bb-storage answers a read at offset equal to the size, so of an empty blob, without asking storage
  (`byte_stream_server.go` at the farm's pinned `ca3d8b4`), and the frontend's existence cache can answer
  `FindMissingBlobs` without it too. On a failure the pre-run writes `--remote_instance_name=dev/cold` into the job's
  bazelrc (beside the download store's settings) and says so in the job's log. The boxes' `tools/bazel` does the same.
  When ThunderBox is back, the next job's probe picks the warm cache again; nothing switches back by hand.
- **Not proven yet.** #2626 proves it in the farm lab (#1828) before anything is applied, with `storage-0` unreachable
  and the frontend, the scheduler and a `dev` worker up:
  - the probe fails, and the job picks `dev/cold`;
  - a **new action** (no cached result) is uploaded, scheduled, executed and its result written under `dev/cold`;
  - `worker-main` is refused registration for `dev/cold`, and `worker-dev` an action-result write under `main`;
  - with `storage-0` back, the probe passes and the job picks `dev`.

  The switch is the client's because none of the stock blobstores this design considered (mirrored, read fallback,
  read caching) is known to answer while one of its backends is unreachable; if the lab shows a server-side
  composition that does, #2626 takes it instead.

### The download store

The store and its filler (the only writer) stay on ThunderBox. The mini PC keeps a read-only copy at the same path in its
node, so the four read-only PVs need no change: each node mounts its own. A timer on the mini PC pulls new entries every
two minutes over SSH with a forced-command, read-only key (`rsync -aH --ignore-existing`: entries are named by their
digest and never change, and `-H` keeps the four digest names as hard links of one file). Fail-closed holds on both
hosts: a missing directory fails the pod's mount (`type: Directory`), and a pin the copy lacks fails a closed run with
the error that names it. With ThunderBox down, a check or gate job on the mini PC can't reach the filler and so runs
closed: only a pull request that adds a pin fails. A closed run on the mini PC up to two minutes after a fill can miss a
pin the store just got; it fails naming it, and a re-enqueue passes.

### Zuul

- **ZooKeeper as an ensemble of one**: `standaloneEnabled=false`, `reconfigEnabled=true`, `server.1=` naming the
  pod's stable name, `myid` 1, as a StatefulSet with a headless Service. Stage 2 adds members by dynamic
  reconfiguration.
- **The database** stays one MariaDB with a stable Service name; stage 2's replication is its own design.
- **The logs** move to the mini PC with the executor and the log server; the old ones are copied over (20 GiB at most)
  so report links keep working.
- **The admin API, the logs and the app tools (#2566)** keep their names; only their forwarders move.

### Stage 2: what it adds

Nothing here is rebuilt: a k3s server joins (`--server https://<mini PC>:6443`), etcd's peer ports (2379–2380) open
between the servers alone, ZooKeeper gains members by reconfiguration, and ThunderBox's node is registered again as a server
(k3s turns no agent into a server in place: a drain, then a rejoin with `--server`). The `aid.ci/control` label then marks where Zuul's single-copy services run, and a new label marks the quorum
members. The Mac mini's node runs no x86 job (its `kubernetes.io/arch` keeps them off).

## 4. The migration, in order

Nothing on ThunderBox is deleted before #2628 passes. Each step's way back has two cases: **before work resumes** (no
event accepted, no job started since the switch), the earlier state is still current and is simply started again;
**after**, the state that moved is the current one, and the way back carries it back first
([below](#the-way-back-once-work-has-resumed)).
Every step starts from merged main, and a step that changes a live address or selector stays a held draft until its
window, as the gate's routing change did (#1926).

| Step | Does | What stops, and for how long | The way back |
| --- | --- | --- | --- |
| 0. Prepare (#2618, #2619, the selectors, `deploy/ci/hosts.json`, `CI_ADMIN_HOST`) | the mini PC's host and datasets; both labels on `ci-node`; the selectors merged and applied | nothing | revert the merge |
| 1. The new cluster (#2624) | drain ([ci-node.md](../../deploy/thunderbox/ci-node.md#before-recreating-or-restarting-the-node)); export the CI namespaces' Secrets from the old cluster straight into the new one; stop the old server, snapshot its datastore; start the mini PC's server with the old key; apply from main; recreate ThunderBox's `ci-k3s-1` as an agent with both labels; the mini PC's node gets the taint, no label and 0 job slots | all of CI, one window (about two hours) | stop the agent, restore ThunderBox's `.env` and override from their `before-` copies, start the old server. ZooKeeper's and the database's data were used in place, so they are current either way; after work has resumed, Secrets the new cluster created or rotated (the farm's refreshed keys) are exported back into the old one first |
| 2. Control to the mini PC (#2625 with #2627) | the mini PC's helpers up (proxy, mirror, broker); drain; stop Zuul and the farm's control; copy ZooKeeper, the database, the usage records and the logs; move the Funnel node's state and the forwarders; move `aid.ci/control` to the mini PC; start | Zuul and the farm, about 30 minutes; webhooks in that window are redelivered from the App | before work resumes: stop the mini PC's copies, move the label back, start ThunderBox's forwarders and Funnel node; the old data there is still current. After: [below](#the-way-back-once-work-has-resumed) |
| 3. The mini PC's slot, worker, copy and cold instance (#2626) | the store's copy synced; `aid.ci/job-slot` 1 on the mini PC; `worker-dev-minipc` there and the HPA at 2; `storage-cold` and `dev/cold` | one `dev` worker pod restarts | `aid.ci/job-slot` 0; `worker-dev-minipc` removed and the HPA at 3; `dev/cold`'s results are discarded with `storage-cold` |
| 4. The proof (#2628) | ThunderBox's node stopped, then the host | by design, ThunderBox's share | start ThunderBox |

Only after step 4 does #2628 retire ThunderBox's old server state and the copies step 2 left.

### The way back once work has resumed

After step 2 the mini PC's ZooKeeper, database, usage records and logs are the only current copies: ThunderBox's
pre-move copies lack every buildset, report and log since, and starting them would revive the scheduler's old
pipeline state. So the way back is step 2 in reverse, never a label move alone:

1. Drain and hold, as for the switch ([ci-node.md](../../deploy/thunderbox/ci-node.md#before-recreating-or-restarting-the-node)),
   then stop every Zuul service and the farm's control parts on the mini PC, so nothing writes.
2. Snapshot ThunderBox's pre-move datasets (`@before-return`), so the return itself has a way back.
3. Copy the mini PC's state back over them while both sides are stopped: ZooKeeper's and the database's data
   directories as Zuul's runbook backs them up ([zuul.md](../../deploy/thunderbox/zuul.md), "Running Zuul"), the usage
   records, and the logs written since the switch (`rsync`, new files only).
4. Move the Funnel node's state back, then `aid.ci/control`, start, and check as after the switch: a check and a gate
   run pass.

Zuul's state is copied only with every Zuul service stopped, in both directions; a copy of a running ZooKeeper or
database is not a backup. #2625 writes this as the runbook's return procedure and rehearses it once on the mini PC
before the real switch, by switching, running one check, and returning.

## 5. The mini PC's budget

[`deploy/minipc/memory-budget.json`](../../deploy/minipc/memory-budget.json) is the budget, in the form of ThunderBox's
`host/memory-budget.json` (kristofk/ThunderBox#142, #2558): fixed groups with their expected use, and the room they
leave CI. `ci/minipc-memory-budget.test.mjs` checks it.

**What keeps a job from starving AID:**

1. **CI is one container with a hard limit**, `ci-k3s-1`'s memory limit, equal to the room: the RAM less every fixed
   group's expected use. Whatever runs in CI, a job, the farm's worker or Zuul, is killed inside that limit and can't
   take AID's or the boxes' memory.
2. **Inside CI, the big consumers go first.** k3s's own process (kubelet and the embedded etcd) runs at
   `oom_score_adj` −999. On the mini PC the control parts' memory requests are raised to their limits (CPU stays as it
   is: Guaranteed would need CPU requests at their limits too, about 15 CPUs), which gives them the lowest score a
   Burstable pod gets, while a job pod requests 128–384 MiB and the worker 2048. When CI hits its limit, the kernel kills
   the process with the most memory plus adjustment: in practice the job's Bazel or the worker's action, the processes
   that grew. #2626 measures it by filling the slot and the worker on purpose
   ([The kill order](../../deploy/minipc/ci/cluster.md#the-kill-order), with the rule and how it is applied).
3. **On the host, AID is killed last**, as ThunderBox's kill order sets it: CI's pods first, then the boxes' compilers.

**The numbers** (MiB; usable RAM 30366, the mini PC's `MemTotal` measured with the integrated GPU's frame buffer at
its 1G minimum, #2619, #2844):

| | MiB | Basis |
| --- | ---: | --- |
| System (Ubuntu, Docker, sshd, the host's Tailscale) | 1024 | expected |
| ZFS ARC | 1536 | `zfs_arc_max` with `zfs_arc_dnode_limit_percent=50` (768 MiB dnode limit, #2858; set by the bootstrap) |
| AID's stack | 3072 | ThunderBox's plan |
| Three T3 boxes | 7168 | measured, #2837: the two bot boxes about 2.8 GiB each at their peaks, `personal-t3codebox` about 1.1 GiB (limits 4096, 4096 and 3072) |
| CI helpers outside k3s | 512 | proxy, mirror, forwarders, Funnel node, broker |
| **CI: `ci-k3s-1`'s limit** | **17054** | the rest |
| — k3s itself (server, etcd, kubelet, containerd, flannel) | 2048 | ThunderBox's is 1920 without etcd |
| — system pods | 256 | |
| — Zuul's services | 3520 | their limits, read from the manifests (web's 768 with room for an admin call, #2661) |
| — Zuul's executor | 2080 | the same |
| — the farm's scheduler, frontend and usage relay | 1024 | the same |
| — the cold storage | 1056 | `storage-0`'s shape |
| — **left for the job slot and the worker** | **7070** | |

The issue's estimate counted AID and the boxes at their 7 GiB in use (2026-12-01); this budget takes ThunderBox's plan
with headroom (9216), so CI's room is smaller than the issue's 28-of-32 sum suggests. On 2026-12-04 the two bot boxes
were raised from 3072 to 4096 MiB, one having reached 2.8 GiB in use: since then the boxes' row is their measured use
(#2837, 6.7 GiB rounded up), and CI's limit gave up the 1024 the row grew by. #2837 checks the total against the
mini PC's measured use once #2625's control parts run there. The budget assumed ThunderBox's 31472 MiB of RAM until
the mini PC's was measured, 1106 less (#2844): CI's limit gave that up too, as the rest.

**The job slot and the worker share 7070.** Each fits alone at its limit (a gate or post pod 6144, the worker 6432).
Both at their limits together would need 12576, 5506 more; at their expected peaks (4096 for a gate or post pod,
`memory-admission.md`; about 2944 for the worker, whose largest recorded action peaked at 2115, plus bb_worker and
headroom: 3072 until the measured RAM left the pool 98 short, #2844) they need 7040. So the
rare moment both peak together costs a retryable OOM of the job or the action, inside CI, which is the trade the owner
accepted for check and gate on ThunderBox (`memory-admission.md`). Lowering either limit instead would make the mini PC
refuse the work ThunderBox accepts.

**Allocatable** follows from the limit: 17054 − 2048 = 15006 MiB, which `K3S_SYSTEM_RESERVED` produces from the
kubelet's view of the host; the memory requests (the control parts at their limits, 7680, the system pods, the slot's
at most 384 and the worker's 2160) fit in it.

**CPU:** `ci-k3s-1` gets 8 of the 12 threads (`cpus: 8`); AID and the boxes keep the rest, and the boxes build on the
farm.

**ThunderBox** gains what leaves it (Zuul's services and executor, the farm's control, and with #2615 AID and the
boxes); its budget is #2558's, in its own repository.

## 6. What the build issues need

The issue bodies are corrected to this design; in short:

- **#2624 (the cluster):** k3s in Docker on both hosts, the server with `--cluster-init`; the inter-host network;
  the service-account key carried over; `zfs_arc_max` set from the budget; the mini PC's taint, and CoreDNS, the metrics server and the local-path
  provisioner placed there; `deploy/ci/hosts.json` and the manifests rendered from it (the API address,
  the executor's `egress-not-host`); `CI_ADMIN_HOST`; the labels and the `nodeSelector`s with their check, applied
  while one node has both labels; the kubelet readers through the API's node proxy; the node and scratch budgets per
  node; the mini PC's `registries.yaml` and pull-through mirror; ThunderBox's `registry-node` published to the mini PC.
  Way back as in step 1.
- **#2625 (Zuul's and the farm's control):** ZooKeeper as an ensemble of one; the state, usage records and logs
  copied; the label moved; the events broker; the farm's frontend and usage relay with the scheduler; the frontend's
  certificate reissued for the Mac's new name; the mini PC's CI backups; the return procedure once work has resumed,
  rehearsed once before the switch.
- **#2626 (the mini PC's slot, worker, copy):** `aid.ci/job-slot`; the launcher counting slots per node and waiting;
  memory admission per node (the mini PC's bounded by `ci-k3s-1`'s limit), or switched off before the second node
  takes a job; `worker-dev-minipc` on the mini PC, the HPA at 2; the store's copy
  and its timer; `storage-cold` and `dev/cold` with the frontend's, the scheduler's and the workers' routing, the
  explicit authorization lists and their negative vectors, proved in the farm lab as above; the clients' round-trip
  probe (jobs and boxes); the
  quota's handling of pods on an unreachable node.
- **#2627 (webhooks and the bots):** the Funnel node `zuul-hooks` moved with its state (the App's URL unchanged), the
  webhook forwarder and the UI forwarder on the mini PC at their addresses; done with #2625's window. Its files and
  steps: [`deploy/minipc/ci/README.md`](../../deploy/minipc/ci/README.md).
- **#2628 (the proof)** is unchanged; its runbook updates include `docs/ci-thunderbox.md`, this file's status, and the
  stale fallback paragraph in `deploy/thunderbox/build-farm.md`.
