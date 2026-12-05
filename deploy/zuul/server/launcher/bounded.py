"""Fixed-namespace pods for Zuul 14.3's Kubernetes driver (AIDepartment#1698).

The upstream driver creates namespaces/RBAC. This adapter keeps its provider,
quota accounting, request assignment and leak collection, but provisions SSH pods
from admin-owned PodTemplates in existing bounded namespaces. No job may supply a
pod spec. Only the launcher loads this module; scheduler validation stays upstream.
"""
import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from enum import StrEnum

from kubernetes.client.exceptions import ApiException
from zuul.driver.kubernetes import KubernetesDriver
from zuul.driver.kubernetes.kubernetesendpoint import KubernetesProviderEndpoint
from zuul.driver.kubernetes.kubernetesmodel import KubernetesInstance
from zuul.driver.kubernetes.kubernetesprovider import KubernetesProvider, KubernetesProviderLabel
from zuul.model import QuotaInformation
from zuul.provider import statemachine


class Resource(statemachine.Resource):
    class Type(StrEnum):
        POD = 'pod'

    def __init__(self, pod):
        super().__init__(pod.metadata.labels or {}, self.Type.POD)
        self.id = pod.metadata.name

    @property
    def unique_id(self):
        return self.id


def namespace(endpoint):
    value = endpoint.connection.connection_config.get('namespace')
    if value not in ('zuul-nodes', 'zuul-gate', 'zuul-post', 'zuul-gate-compute'):
        raise ValueError('bounded Kubernetes connection requires an AID node namespace')
    return value


NAMESPACES = ('zuul-nodes', 'zuul-gate', 'zuul-post', 'zuul-gate-compute')
# Gate and post pods rank ahead of check pods (ci/zuul/memory-admission.md, "Priority").
RELEASE_NAMESPACES = ('zuul-gate', 'zuul-post', 'zuul-gate-compute')
# Admission is on only while this file exists: the optional ConfigMap job-admission.
# Without it the launcher behaves as before.
ADMISSION_FILE = os.environ.get('AID_JOB_ADMISSION', '/etc/aid-admission/admission.json')
# The host's memory: a container on the k3s node sees the host's /proc/meminfo.
MEMINFO = os.environ.get('AID_MEMINFO', '/proc/meminfo')
# A waiter rechecks every five seconds; one not seen for this long has gone (its request
# was cancelled or its launch failed) and no longer holds back later ones.
WAITER_EXPIRY = 30
# A pod defers to earlier-ranked waiters for at most this long from when it began waiting
# itself; after that it starts as soon as it fits, whatever arrives later. A busy gate always
# has a pod waiting, and deferring without a bound starved every check pod on 2026-12-01 (#2558).
ORDER_HOLD = 60
# Each node's job slots (#2626, ci/zuul/two-hosts.md, "Job slots"): an extended resource the admin sets on the node's
# status, which a job-node PodTemplate requests once deploy/ci/placement.json turns it on. A template that requests none
# is not counted, and the launcher reads no node.
JOB_SLOT = 'aid.ci/job-slot'
# A taint with one of these effects keeps a pod that doesn't tolerate it off the node.
BLOCKING_EFFECTS = ('NoSchedule', 'NoExecute')
# A pod being deleted on a node that stopped answering (ThunderBox down) never goes, since its kubelet can't confirm,
# and holds its node's quota and slot. Once its deletion's grace has passed by this long and its node is still not
# Ready, it is deleted at once (deploy/ci/placement.json's jobNodeLost, which a test holds this to).
FORCE_DELETE_AFTER = 60
_admission_lock = threading.Lock()
_waiting = {}
_started = {}


def admission():
    """{floorMiB, rampSeconds, expectedMiB: {namespace: MiB}}, or None while admission is off."""
    try:
        with open(ADMISSION_FILE, encoding='utf-8') as source:
            config = json.load(source)
    except FileNotFoundError:
        return None
    floor, ramp, expected = config.get('floorMiB'), config.get('rampSeconds'), config.get('expectedMiB')
    if (type(floor) is not int or floor < 0 or type(ramp) is not int or ramp <= 0
            or not isinstance(expected, dict) or set(expected) != set(NAMESPACES)
            or any(type(v) is not int or v <= 0 for v in expected.values())):
        raise ValueError('job admission needs integer floorMiB >= 0, rampSeconds > 0 and '
                         'expectedMiB > 0 for each of ' + ', '.join(NAMESPACES))
    return config


def available():
    """The host's MemAvailable in MiB; an unreadable value fails the launch visibly."""
    with open(MEMINFO, encoding='ascii') as source:
        for line in source:
            name, _, rest = line.partition(':')
            if name == 'MemAvailable':
                value, unit = rest.split()
                if unit != 'kB':
                    raise ValueError(f'MemAvailable in {unit}, not kB')
                return int(value) / 1024
    raise ValueError(f'no MemAvailable in {MEMINFO}')


def adopt(api, ns, name, tags):
    """True when this node's pod already exists (a retry after an uncertain create, or a
    launcher restart): it already uses its memory and is never admitted again, so it can
    run, finish and be deleted. A pod of another node under the name is refused."""
    try:
        existing = api.read_namespaced_pod(name, ns)
    except ApiException as error:
        if error.status == 404:
            return False
        raise
    if any((existing.metadata.labels or {}).get(k) != v for k, v in tags.items()):
        raise ValueError('pod name collision with another node')
    _waiting.pop(name, None)
    return True


def admit(ns, name, rank, config):
    """Whether a new pod may start now: the host's MemAvailable, less the expected peak of
    the pods started in the last rampSeconds (MemAvailable sees them only as they grow) and
    this pod's own, must stay at or above floorMiB. While it has waited less than ORDER_HOLD
    seconds itself, a pod also waits for any earlier-ranked waiter."""
    now = time.monotonic()
    for key in [key for key, (_, seen, _) in _waiting.items() if now - seen > WAITER_EXPIRY]:
        del _waiting[key]
    for key in [key for key, (_, at) in _started.items() if now - at > config['rampSeconds']]:
        del _started[key]
    since = _waiting[name][2] if name in _waiting else now
    _waiting[name] = (rank, now, since)
    if now - since < ORDER_HOLD and any(other < rank for key, (other, _, _) in _waiting.items() if key != name):
        return False
    # A retry after an uncertain create never counts its own reservation twice.
    ramping = sum(config['expectedMiB'][started_ns] for key, (started_ns, _) in _started.items() if key != name)
    if available() - ramping - config['expectedMiB'][ns] < config['floorMiB']:
        return False
    del _waiting[name]
    _started[name] = (ns, now)
    return True


def slots_requested(pod):
    """How many job slots a pod (a dict, as sent to the API) requests: its containers' limits, else requests."""
    total = 0
    for container in pod['spec'].get('containers', []):
        resources = container.get('resources') or {}
        value = (resources.get('limits') or {}).get(JOB_SLOT, (resources.get('requests') or {}).get(JOB_SLOT))
        if value is not None:
            total += int(value)
    return total


def _tolerates(tolerations, taint):
    for t in tolerations or []:
        get = t.get if isinstance(t, dict) else (lambda k, t=t: getattr(t, k, None))
        if get('effect') not in (None, '', taint.effect):
            continue
        if get('operator') == 'Exists':
            if get('key') in (None, '', taint.key):
                return True
        elif get('key') == taint.key and (get('value') or '') == (taint.value or ''):
            return True
    return False


def _eligible(node, pod):
    """Whether the scheduler could place the pod on this node: ready, schedulable, its selector's labels, every
    blocking taint tolerated."""
    if node.spec and node.spec.unschedulable:
        return False
    if not any(c.type == 'Ready' and c.status == 'True' for c in (node.status.conditions or [])):
        return False
    labels = node.metadata.labels or {}
    if any(labels.get(k) != v for k, v in (pod['spec'].get('nodeSelector') or {}).items()):
        return False
    return all(_tolerates(pod['spec'].get('tolerations'), taint)
               for taint in (node.spec.taints if node.spec and node.spec.taints else [])
               if taint.effect in BLOCKING_EFFECTS)


def _pod_slots(pod):
    return sum(int(((c.resources.limits if c.resources else None) or {}).get(JOB_SLOT, 0)
                   or ((c.resources.requests if c.resources else None) or {}).get(JOB_SLOT, 0))
               for c in pod.spec.containers or [])


def free_slot(api, pod):
    """Whether a node the pod may land on has a job slot free (#2626). The slots in use are those of every job pod
    of the four namespaces that hasn't ended: a bound pod's on its node, an unbound one's (Pending, not yet placed)
    against the free total, since it may take any node's. The launcher then waits in START, as on a quota
    rejection, instead of creating a pod the scheduler would leave Pending past its launch timeout."""
    used, unbound = {}, 0
    for ns in NAMESPACES:
        for other in api.list_namespaced_pod(ns).items:
            if other.status.phase in ('Succeeded', 'Failed'):
                continue
            slots = _pod_slots(other)
            if not slots:
                continue
            if other.spec.node_name:
                used[other.spec.node_name] = used.get(other.spec.node_name, 0) + slots
            else:
                unbound += slots
    free = 0
    for node in api.list_node().items:
        allocatable = int((node.status.allocatable or {}).get(JOB_SLOT, 0))
        if allocatable and _eligible(node, pod):
            free += max(0, allocatable - used.get(node.metadata.name, 0))
    return free - unbound >= slots_requested(pod)


def instance(pod):
    result = KubernetesInstance('pod', pod.metadata.name,
                                pod.metadata.labels or {}, QuotaInformation(pods=1))
    result.interface_ip = pod.status.pod_ip
    result.private_ipv4 = pod.status.pod_ip
    return result


def quota_exceeded(error):
    """Recognize ResourceQuota admission, never an RBAC/policy denial."""
    if error.status != 403:
        return False
    try:
        status = json.loads(error.body)
    except (TypeError, ValueError):
        return False
    return (isinstance(status, dict) and status.get('reason') == 'Forbidden'
            and isinstance(status.get('message'), str)
            and 'exceeded quota:' in status['message'])


class Create(statemachine.StateMachine):
    def __init__(self, endpoint, node, hostname, label, flavor, image, log):
        super().__init__(node.create_state)
        self.endpoint, self.node, self.hostname = endpoint, node, hostname
        self.label = label
        self.retry_after = 0
        namespace(endpoint)
        if label.kind != 'pod' or image.connection_type != 'ssh':
            raise ValueError('bounded Kubernetes nodes require kind pod and SSH')

    def advance(self):
        ep, node = self.endpoint, self.node
        ns = namespace(ep)
        if self.state == self.START:
            if time.monotonic() < self.retry_after:
                return
            # Persist the identity before create: an interrupted/failed launch must
            # still be deletable. A retry after an uncertain API answer is idempotent.
            node.kubernetes_namespace_id = self.hostname
            template = ep.core_client.read_namespaced_pod_template('job-node', ns)
            pod = ep.core_client.api_client.sanitize_for_serialization(template.template)
            pod = copy.deepcopy(pod)
            pod['apiVersion'], pod['kind'] = 'v1', 'Pod'
            pod['metadata'] = {'name': self.hostname, 'labels': {
                **pod.get('metadata', {}).get('labels', {}), **node.tags}}
            if pod['spec'].get('restartPolicy') != 'Never':
                raise ValueError('job-node PodTemplate must use restartPolicy Never')
            for container in pod['spec']['containers']:
                if not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', container['image']):
                    raise ValueError('job-node PodTemplate image must be pinned by digest')
            # Rank: gate and post before check, then the oldest request first.
            rank = (ns not in RELEASE_NAMESPACES, getattr(node, 'request_time', None) or 0, node.uuid)
            created = None
            with _admission_lock:
                config = admission()
                slots = slots_requested(pod)
                if (config is not None or slots) and adopt(ep.core_client, ns, self.hostname, node.tags):
                    pass
                # Job slots (#2626): stay in START, like a quota rejection, until a node
                # this pod may land on has a slot free.
                elif slots and not free_slot(ep.core_client, pod):
                    self.retry_after = time.monotonic() + 5
                    return
                # Memory admission (#2558): stay in START, like a quota rejection,
                # until the host has the memory this pod is expected to take.
                elif config is not None and not admit(ns, self.hostname, rank, config):
                    self.retry_after = time.monotonic() + 5
                    return
                else:
                    try:
                        ep.core_client.create_namespaced_pod(ns, pod)
                    except ApiException as error:
                        created = error
                        # A definite refusal (4xx; 409 means the pod exists) created nothing:
                        # release its ramp reservation. A 5xx, or status 0 (the client's wrap of a
                        # transport failure, perhaps after the create), may have created it: keep it.
                        if 400 <= error.status < 500 and error.status != 409:
                            _started.pop(self.hostname, None)
            if created is not None:
                error = created
                if quota_exceeded(error):
                    # Stay REQUESTED: upstream rechecks N-slot provider quota
                    # and resets the launch clock while in START. Admission can
                    # race its cache, or unmanaged/terminating pods can fill the
                    # namespace. Only API admission confirms a slot is free.
                    self.retry_after = time.monotonic() + 5
                    return
                if error.status != 409:
                    raise error
                existing = ep.core_client.read_namespaced_pod(self.hostname, ns)
                if any((existing.metadata.labels or {}).get(k) != v for k, v in node.tags.items()):
                    raise ValueError('pod name collision with another node') from error
            self.state = 'waiting for pod'
        if self.state == 'waiting for pod':
            pod = ep.core_client.read_namespaced_pod(self.hostname, ns)
            if pod.status.phase in ('Failed', 'Succeeded'):
                raise RuntimeError(f'job pod ended before readiness: {pod.status.phase}')
            if pod.metadata.deletion_timestamp or not pod.status.pod_ip:
                return
            if not any(c.type == 'Ready' and c.status == 'True' for c in pod.status.conditions or []):
                return
            node.updateFromInstance(instance(pod))
            self.state = self.COMPLETE
        if self.state == self.COMPLETE:
            self.complete = True


class Delete(statemachine.StateMachine):
    def __init__(self, endpoint, node, log):
        super().__init__(node.delete_state)
        self.endpoint, self.node = endpoint, node

    def fail(self):
        # Launcher._cleanupNode invokes fail() on API errors AND its deletion
        # timeout, then drops a completed allocation. A pod's absence is the only
        # completion signal here. Retain the node/quota and start another attempt.
        self.state, self.complete = self.START, False
        self.start_time = time.time()

    def advance(self):
        # The deterministic name also covers an API create that succeeded just
        # before the launcher lost its ZooKeeper context and rolled back fields.
        name = self.node.kubernetes_namespace_id or f'np{self.node.uuid}'
        ns, api = namespace(self.endpoint), self.endpoint.core_client
        if self.state == self.START:
            try:
                api.delete_namespaced_pod(name, ns)
            except ApiException as error:
                if error.status != 404:
                    raise
            self.state = 'waiting for deletion'
        try:
            pod = api.read_namespaced_pod(name, ns)
        except ApiException as error:
            if error.status != 404:
                raise
            self.state, self.complete = self.COMPLETE, True
            return
        if lost(api, pod):
            api.delete_namespaced_pod(name, ns, grace_period_seconds=0)


def lost(api, pod):
    """Whether a pod being deleted is stuck on a node that stopped answering: its deletion's grace ended more than
    FORCE_DELETE_AFTER seconds ago, and its node is not Ready (or gone)."""
    deleting = pod.metadata.deletion_timestamp
    if deleting is None or not getattr(pod.spec, 'node_name', None):
        return False
    if (datetime.now(timezone.utc) - deleting).total_seconds() < FORCE_DELETE_AFTER:
        return False
    try:
        node = api.read_node(pod.spec.node_name)
    except ApiException as error:
        if error.status != 404:
            raise
        return True
    return not any(c.type == 'Ready' and c.status == 'True' for c in (node.status.conditions or []))


class Endpoint(KubernetesProviderEndpoint):
    def startEndpoint(self):
        namespace(self)
        super().startEndpoint()

    def listInstances(self):
        for pod in self.core_client.list_namespaced_pod(namespace(self)).items:
            yield instance(pod)

    def listResources(self, providers):
        for pod in self.core_client.list_namespaced_pod(namespace(self)).items:
            yield Resource(pod)

    def getResourceTypes(self):
        return Resource.Type

    def deleteResource(self, resource):
        try:
            self.core_client.delete_namespaced_pod(resource.id, namespace(self))
        except ApiException as error:
            if error.status != 404:
                raise

    def getQuotaForLabel(self, label):
        return QuotaInformation(pods=1)


def install():
    # ProviderNode and Provider are serialized Zuul variable-base classes and may
    # not be subclassed. Keep their registered types and replace only lifecycle
    # factories in the launcher. The scheduler uses the upstream schema unchanged.
    def create(provider, node, image_external_id, log):
        label = provider.labels[node.label]
        return Create(provider.endpoint, node, f'np{node.uuid}', label,
                      provider.flavors[label.flavor], provider.images[label.image], log)

    def parse_label(provider, label_config, provider_config, connection):
        label = KubernetesProviderLabel(label_config, provider_config)
        # Upstream assumes kubectl and forcibly disables this in __init__.
        # These nodes use SSH: nodescan must populate known_hosts and inventory
        # must never select StrictHostKeyChecking=false, including for post.
        label.host_key_checking = True
        return label

    def delete(provider, node, log):
        return Delete(provider.endpoint, node, log)

    KubernetesProvider.parseLabel = parse_label
    KubernetesProvider.getCreateStateMachine = create
    KubernetesProvider.getDeleteStateMachine = delete
    KubernetesDriver._endpoint_class = Endpoint
