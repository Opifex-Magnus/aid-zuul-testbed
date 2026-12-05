"""Run with the pinned Zuul 14.3 runtime; no cluster or credentials required."""
import unittest
import collections
import json
import logging
import time
from contextlib import nullcontext
from types import SimpleNamespace as S
from unittest.mock import Mock, patch

from kubernetes.client import ApiClient
from kubernetes.client.exceptions import ApiException
from zuul.driver.kubernetes import KubernetesDriver
from zuul.launcher.server import Launcher
from zuul.model import ProviderNode, QuotaInformation
from zuul.zk.launcher import NodeCache
from check_ssh import check_labels
from zuul.driver.kubernetes.kubernetesmodel import KubernetesProviderNode
import bounded


def pod(name='np0123456789abc', ready=True, phase='Running', labels=None):
    return S(metadata=S(name=name, labels=labels or {}, deletion_timestamp=None),
             status=S(pod_ip='10.42.0.5', phase=phase,
                      conditions=[S(type='Ready', status='True' if ready else 'False')]))


def api_error(status, body):
    # The pinned Kubernetes client's ApiException accepts an HTTP response,
    # not a body keyword. Match the response interface used by its REST client.
    response = S(status=status, reason='test response',
                 data=body if isinstance(body, str) else json.dumps(body),
                 getheaders=lambda: {})
    return ApiException(http_resp=response)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.api_client = ApiClient()
        self.template = {'metadata': {'labels': {'app.kubernetes.io/name': 'zuul-node'}},
                         'spec': {'restartPolicy': 'Never', 'containers': [
                             {'name': 'node', 'image': 'registry/node@sha256:' + 'a' * 64}]}}
        self.api.read_namespaced_pod_template.return_value = S(template=self.template)
        self.endpoint = S(connection=S(connection_config={'namespace': 'zuul-nodes'}), core_client=self.api)
        self.node = S(uuid='0123456789abcdef', create_state={}, delete_state={}, kubernetes_namespace_id=None,
                      tags={'zuul_node_uuid': '0123456789abcdef'}, updateFromInstance=Mock())
        self.label, self.image = S(kind='pod'), S(connection_type='ssh')
        self.api.read_namespaced_pod.return_value = pod(labels=self.node.tags)

    def create(self):
        return bounded.Create(self.endpoint, self.node, 'np0123456789abc', self.label, None, self.image, None)

    def test_ready_node_uses_only_admin_template_and_no_namespace_or_rbac_calls(self):
        for ns in ('zuul-nodes', 'zuul-gate', 'zuul-post', 'zuul-gate-compute'):
            with self.subTest(namespace=ns):
                self.api.reset_mock()
                self.endpoint.connection.connection_config['namespace'] = ns
                machine = self.create()
                machine.advance()
                self.assertTrue(machine.complete)
                self.assertEqual(self.node.kubernetes_namespace_id, 'np0123456789abc')
                self.api.read_namespaced_pod_template.assert_called_once_with('job-node', ns)
                args = self.api.create_namespaced_pod.call_args.args
                self.assertEqual(args[0], ns)
                self.assertEqual(args[1]['spec'], self.template['spec'])
                self.assertEqual(args[1]['metadata']['labels']['zuul_node_uuid'], self.node.tags['zuul_node_uuid'])
                self.assertEqual([c[0] for c in self.api.mock_calls], [
                    'read_namespaced_pod_template', 'create_namespaced_pod', 'read_namespaced_pod'])
                self.assertEqual(self.node.updateFromInstance.call_args.args[0].interface_ip, '10.42.0.5')

    def test_waits_for_ssh_readiness_without_recreating(self):
        self.api.read_namespaced_pod.return_value = pod(ready=False)
        machine = self.create()
        machine.advance()
        self.assertFalse(machine.complete)
        self.node.updateFromInstance.assert_not_called()
        self.api.read_namespaced_pod.return_value = pod()
        machine.advance()
        self.assertTrue(machine.complete)
        self.api.create_namespaced_pod.assert_called_once()

    def test_completed_or_failed_pod_is_not_a_usable_node(self):
        for phase in ('Succeeded', 'Failed'):
            self.api.read_namespaced_pod.return_value = pod(phase=phase)
            with self.assertRaisesRegex(RuntimeError, 'ended before readiness'):
                self.create().advance()

    def test_launch_retry_adopts_only_its_own_pod(self):
        self.api.create_namespaced_pod.side_effect = ApiException(status=409)
        machine = self.create()
        machine.advance()
        self.assertTrue(machine.complete)
        self.api.read_namespaced_pod.return_value = pod(labels={'zuul_node_uuid': 'another'})
        with self.assertRaisesRegex(ValueError, 'collision'):
            self.create().advance()

    def test_only_resource_quota_admission_waits(self):
        for status, body in (
                (403, {'reason': 'Forbidden', 'message': 'RBAC denied'}),
                (403, {'reason': 'Forbidden', 'message': 'violates PodSecurity'}),
                (403, 'not JSON'), (403, []),
                (403, {'reason': 'Forbidden', 'message': None}), (503, None)):
            with self.subTest(status=status, body=body):
                self.api.create_namespaced_pod.side_effect = api_error(status, body)
                with self.assertRaises(ApiException):
                    self.create().advance()

    def test_upstream_launcher_waits_for_n_slots_and_confirmed_deletion(self):
        # Real launcher create loop, quota arithmetic and NodeCache accounting;
        # only ZK persistence, Kubernetes and nodescan are stand-ins.
        for capacity in (1, 2, 4):
            with self.subTest(capacity=capacity):
                self.setUp()
                log = Mock()
                cache = object.__new__(NodeCache)
                cache._cached_objects = {}
                cache._provider_quota_used = collections.defaultdict(QuotaInformation)
                cached_quota = {}
                provider = S(resource_limits={'pods': capacity}, canonical_name='bounded',
                             name='bounded', endpoint=self.endpoint, launch_timeout=60)

                def account(node):
                    NodeCache._handleQuota(cache, ProviderNode.ALLOCATED_STATES,
                        cached_quota, cache._provider_quota_used,
                        None, None, None, node.uuid, node)

                launcher = S(log=log, wake_event=Mock(),
                    createZKContext=lambda *args: nullcontext(None),
                    _getProviderForNode=lambda node: provider,
                    getImageExternalId=lambda *args: None,
                    _emitMessages=lambda *args: None,
                    _setSubnodeStates=lambda *args: None,
                    _checkNodescanRequest=lambda *args: True,
                    getProviderQuota=lambda p: QuotaInformation(default=float('inf')),
                    _getUniqueProviders=lambda: [provider], api=S(nodes_cache=cache))
                launcher.getProviderQuotaAvailable = lambda *a, **kw: Launcher.getProviderQuotaAvailable(launcher, *a, **kw)
                launcher.doesProviderHaveQuotaForNode = lambda *a: Launcher.doesProviderHaveQuotaForNode(launcher, *a)
                provider.getCreateStateMachine = lambda node, *a: bounded.Create(
                    self.endpoint, node, 'np' + node.uuid, self.label, None, self.image, log)
                self.node._lock = None
                self.node.activeContext = lambda ctx: nullcontext(None)
                self.node.create_state_machine = None
                self.node.State = ProviderNode.State
                self.node.state = ProviderNode.State.REQUESTED
                self.node.quota = QuotaInformation(pods=1)
                self.node.provider = provider.canonical_name
                self.node.subnodes = []
                self.node.releaseLock = Mock()
                def set_state(state):
                    self.node.state = state
                    account(self.node)
                self.node.setState = set_state
                cache._cached_objects[self.node.uuid] = self.node
                predecessors = []
                for index in range(capacity):
                    predecessor = S(uuid=str(index), provider=provider.canonical_name,
                        # USED is retained during cleanup in Zuul 14.3;
                        # it has no separate DELETING provider-node state.
                        state=ProviderNode.State.USED, quota=QuotaInformation(pods=1),
                        delete_state={}, kubernetes_namespace_id='old' + str(index))
                    cache._cached_objects[predecessor.uuid] = predecessor
                    account(predecessor)
                    predecessors.append(predecessor)
                Launcher._checkNodeCreate(launcher, self.node, log)
                self.api.create_namespaced_pod.assert_not_called()
                deletion = bounded.Delete(self.endpoint, predecessors[0], log)
                deletion.advance()  # DELETE accepted, pod still present
                self.assertFalse(deletion.complete)
                Launcher._checkNodeCreate(launcher, self.node, log)
                self.api.create_namespaced_pod.assert_not_called()
                self.api.read_namespaced_pod.side_effect = ApiException(status=404)
                deletion.advance()
                self.assertTrue(deletion.complete)
                del cache._cached_objects[predecessors[0].uuid]
                account(predecessors[0])

                # Cached slot is free, but API admission still sees full quota
                # (unmanaged pod or delayed quota reconciliation).
                self.api.create_namespaced_pod.side_effect = api_error(403,
                    {'reason': 'Forbidden', 'message':
                     'pods "np": forbidden: exceeded quota: budget, requested: pods=1'})
                self.api.read_namespaced_pod.side_effect = None
                with patch('time.time', return_value=time.time() + provider.launch_timeout * 10), \
                     patch('bounded.time.monotonic', return_value=100):
                    Launcher._checkNodeCreate(launcher, self.node, log)
                    machine = self.node.create_state_machine
                    self.assertEqual(machine.state, machine.START)
                    self.assertEqual(self.node.state, ProviderNode.State.REQUESTED)
                    self.assertFalse(machine.complete)
                    # No hammering the API during the retry delay.
                    Launcher._checkNodeCreate(launcher, self.node, log)
                    self.api.create_namespaced_pod.assert_called_once()
                self.node.create_state = machine.toDict()
                self.node.create_state_machine = None  # launcher restart
                self.api.create_namespaced_pod.side_effect = None
                Launcher._checkNodeCreate(launcher, self.node, log)
                self.assertEqual(self.node.state, ProviderNode.State.READY)
                self.assertEqual(cache.getQuota(provider).getResources()['pods'], capacity)
                self.assertEqual(self.api.create_namespaced_pod.call_count, 2)
                self.node.updateFromInstance.assert_called_once()

    def test_delete_waits_until_pod_is_gone_and_survives_restart(self):
        self.node.kubernetes_namespace_id = 'np0123456789abc'
        machine = bounded.Delete(self.endpoint, self.node, None)
        machine.advance()
        self.assertFalse(machine.complete)
        self.api.delete_namespaced_pod.assert_called_once_with('np0123456789abc', 'zuul-nodes')
        self.node.delete_state = machine.toDict()
        resumed = bounded.Delete(self.endpoint, self.node, None)
        self.api.read_namespaced_pod.side_effect = ApiException(status=404)
        resumed.advance()
        self.assertTrue(resumed.complete)
        self.api.delete_namespaced_pod.assert_called_once()

    def test_failed_launch_still_has_a_deletable_identity(self):
        self.api.create_namespaced_pod.side_effect = ApiException(status=503)
        with self.assertRaises(ApiException):
            self.create().advance()
        self.assertEqual(self.node.kubernetes_namespace_id, 'np0123456789abc')
        self.api.delete_namespaced_pod.side_effect = ApiException(status=404)
        self.api.read_namespaced_pod.side_effect = ApiException(status=404)
        machine = bounded.Delete(self.endpoint, self.node, None)
        machine.advance()
        self.assertTrue(machine.complete)

    def test_delete_after_uncertain_create_reconstructs_identity(self):
        self.api.read_namespaced_pod.side_effect = ApiException(status=404)
        machine = bounded.Delete(self.endpoint, self.node, None)
        machine.advance()
        self.api.delete_namespaced_pod.assert_called_once_with('np0123456789abcdef', 'zuul-nodes')
        self.assertTrue(machine.complete)

    def test_api_failures_are_not_deletion_success(self):
        self.node.kubernetes_namespace_id = 'np0123456789abc'
        self.api.delete_namespaced_pod.side_effect = ApiException(status=403)
        with self.assertRaises(ApiException):
            bounded.Delete(self.endpoint, self.node, None).advance()

    def test_upstream_cleanup_retains_failed_timed_out_and_restarted_deletes(self):
        # Exercise the real caller: it calls fail() on both exceptions and
        # DELETE_TIMEOUT. Its ZK/tracing boundary is the only stand-in.
        log = Mock()
        launcher = S(log=log, createZKContext=lambda *args: nullcontext(None),
                     _getProviderForNode=lambda *args, **kwargs: S(
                         driver=S(name='kubernetes'),
                         getDeleteStateMachine=lambda node, log: bounded.Delete(self.endpoint, node, log)),
                     nodescan_worker=Mock(), wake_event=Mock(), api=Mock(),
                     tracer=S(start_as_current_span=lambda *args, **kwargs: nullcontext(None)),
                     DELETE_TIMEOUT=Launcher.DELETE_TIMEOUT)
        self.node._lock = None
        self.node.activeContext = lambda ctx: nullcontext(None)
        self.node.nodescan_request = None
        self.node.delete_state_machine = None
        self.node.state = ProviderNode.State.USED
        self.node.State = ProviderNode.State
        self.node.request_id = 'request'
        self.node.delete = Mock()
        self.node.releaseLock = Mock()
        self.node.span_info = None
        self.node.getSpanAttributes = lambda: {}
        launcher.api.getNodesetRequest.return_value = None
        for status in (503, 403):
            self.api.delete_namespaced_pod.side_effect = ApiException(status=status)
            Launcher._cleanupNode(launcher, self.node, log)
            self.assertFalse(self.node.delete_state_machine.complete)
            self.node.delete.assert_not_called()
        self.api.delete_namespaced_pod.side_effect = None
        self.api.read_namespaced_pod.side_effect = ApiException(status=503)
        Launcher._cleanupNode(launcher, self.node, log)
        self.node.delete.assert_not_called()
        machine = self.node.delete_state_machine
        machine.start_time = time.time() - Launcher.DELETE_TIMEOUT - 1
        Launcher._cleanupNode(launcher, self.node, log)
        self.assertFalse(machine.complete, 'the upstream timeout must retain the allocation')
        self.node.delete.assert_not_called()
        self.node.delete_state = machine.toDict()
        self.node.delete_state_machine = None  # launcher restart
        self.api.read_namespaced_pod.side_effect = None
        Launcher._cleanupNode(launcher, self.node, log)
        self.node.delete.assert_not_called()  # still terminating
        self.api.read_namespaced_pod.side_effect = ApiException(status=404)
        with patch('zuul.launcher.server.tracing.restoreSpan'), \
             patch('zuul.launcher.server.trace.use_span', return_value=nullcontext(None)):
            Launcher._cleanupNode(launcher, self.node, log)
        self.assertTrue(self.node.delete_state_machine.complete)
        self.node.delete.assert_called_once()
        self.node.releaseLock.assert_called_once()

    def test_real_provider_labels_scan_ssh_and_populate_executor_known_hosts(self):
        check_labels([dict(name=name, kind='pod', image=name, flavor=name, spec={},
                           project_canonical_name='github.com/kristofk/aid-zuul-config')
                      for name in ('aid-node', 'aid-gate-node', 'aid-post-node')])

    def test_namespace_kind_connection_and_unpinned_images_fail_closed(self):
        self.endpoint.connection.connection_config['namespace'] = 'zuul'
        with self.assertRaises(ValueError):
            self.create()
        self.endpoint.connection.connection_config['namespace'] = 'zuul-nodes'
        self.label.kind = 'namespace'
        with self.assertRaises(ValueError):
            self.create()
        self.label.kind = 'pod'
        self.image.connection_type = 'kubectl'
        with self.assertRaises(ValueError):
            self.create()
        self.image.connection_type = 'ssh'
        self.template['spec']['containers'][0]['image'] = 'registry/node:latest'
        with self.assertRaisesRegex(ValueError, 'pinned by digest'):
            self.create().advance()
        self.api.create_namespaced_pod.assert_not_called()

    def test_leaks_are_pods_and_collection_never_deletes_a_namespace(self):
        self.api.list_namespaced_pod.return_value = S(items=[pod(labels=self.node.tags)])
        resources = list(bounded.Endpoint.listResources(self.endpoint, []))
        self.assertEqual(resources[0].metadata, self.node.tags)
        self.assertEqual(resources[0].type, 'pod')
        bounded.Endpoint.deleteResource(self.endpoint, resources[0])
        self.api.delete_namespaced_pod.assert_called_once_with('np0123456789abc', 'zuul-nodes')
        instances = list(bounded.Endpoint.listInstances(self.endpoint))
        self.assertEqual(instances[0].external_id, 'pod=np0123456789abc')
        self.assertEqual(instances[0].getQuotaInformation().getResources()['pods'], 1)

    def test_additive_install_keeps_static_driver_factories_and_reuse(self):
        from zuul.driver.static import StaticDriver
        from zuul.driver.static.staticprovider import StaticProvider
        before = (StaticDriver._endpoint_class, StaticProvider.parseLabel,
                  StaticProvider.getCreateStateMachine, StaticProvider.getDeleteStateMachine)
        bounded.install()
        self.assertEqual(before, (StaticDriver._endpoint_class, StaticProvider.parseLabel,
                                  StaticProvider.getCreateStateMachine, StaticProvider.getDeleteStateMachine))
        for name in ('aid-node', 'aid-gate-node', 'aid-post-node', 'aid-staging-node'):
            label = StaticProvider.parseLabel(None, dict(name=name, image=name, flavor=name, config_hash='regression',
                project_canonical_name='github.com/kristofk/aid-zuul-config'), {}, None)
            self.assertTrue(label.reuse)
            self.assertTrue(label.host_key_checking)
        driver = KubernetesDriver()
        for part, ns in [('check', 'zuul-nodes'), ('gate', 'zuul-gate'), ('post', 'zuul-post'), ('gate-compute', 'zuul-gate-compute')]:
            connection = driver.getConnection(f'aid-{part}-pods', dict(driver='kubernetes', namespace=ns))
            self.assertEqual(bounded.namespace(S(connection=connection)), ns)

    def test_factory_is_compatible_with_pinned_upstream_and_node_driver_data(self):
        bounded.install()
        self.assertIs(KubernetesDriver._endpoint_class, bounded.Endpoint)
        node = KubernetesProviderNode()
        node._set(kubernetes_namespace_id='np0123456789abc')
        self.assertEqual(node.getDriverData(), {'kubernetes_namespace_id': 'np0123456789abc'})
        driver = KubernetesDriver()
        with patch('zuul.provider.QuotaCache'):
            endpoint = driver._getEndpoint(None, S(connection_name='bounded', connection_config={'namespace': 'zuul-nodes'}), 'system')
        self.assertIsInstance(endpoint, bounded.Endpoint)
        self.assertIs(endpoint.driver, driver)




class MemoryAdmission(unittest.TestCase):
    """#2558: a job pod starts only while the host has its expected memory; ci/zuul/memory-admission.md."""

    def setUp(self):
        import tempfile, os
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = os.path.join(self.dir.name, 'admission.json')
        self.meminfo = os.path.join(self.dir.name, 'meminfo')
        self.free(16384)
        for name, value in (('ADMISSION_FILE', self.file), ('MEMINFO', self.meminfo)):
            patcher = patch.object(bounded, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for registry in (bounded._waiting, bounded._started):
            registry.clear()
            self.addCleanup(registry.clear)
        self.pods = {ns: [] for ns in bounded.NAMESPACES}
        self.api = Mock()
        self.api.api_client = ApiClient()

        def create(ns, spec):
            self.pods[ns].append(S(name=spec['metadata']['name'], labels=spec['metadata']['labels']))

        def read(name, ns):
            for existing in self.pods[ns]:
                if existing.name == name:
                    return pod(name, labels=existing.labels or {})
            raise api_error(404, {'reason': 'NotFound'})
        self.api.create_namespaced_pod.side_effect = create
        self.api.read_namespaced_pod.side_effect = read

    def free(self, mib):
        with open(self.meminfo, 'w', encoding='ascii') as out:
            out.write(f'MemTotal:       32227768 kB\nMemFree:          500000 kB\nMemAvailable:   {mib * 1024:>10} kB\n')

    def configure(self, floor=3072, ramp=120, check=2048, other=4096):
        with open(self.file, 'w', encoding='utf-8') as out:
            json.dump({'floorMiB': floor, 'rampSeconds': ramp, 'expectedMiB': {
                'zuul-nodes': check, 'zuul-gate': other, 'zuul-gate-compute': other, 'zuul-post': other}}, out)

    def machine(self, ns, name, request_time, tags=None):
        template = {'metadata': {'labels': {}}, 'spec': {'restartPolicy': 'Never', 'containers': [
            {'name': 'node', 'image': 'registry/node@sha256:' + 'a' * 64}]}}
        api = Mock(wraps=self.api)
        api.api_client = self.api.api_client
        api.read_namespaced_pod_template.return_value = S(template=template)
        node = S(uuid=name, create_state={}, delete_state={}, kubernetes_namespace_id=None, tags=tags or {},
                 request_time=request_time, updateFromInstance=Mock())
        endpoint = S(connection=S(connection_config={'namespace': ns}), core_client=api)
        return bounded.Create(endpoint, node, name, S(kind='pod'), None, S(connection_type='ssh'), None)

    def step(self, machine):
        machine.retry_after = 0
        machine.advance()
        return machine.state

    def test_the_shipped_figures_are_valid_and_admit_as_the_plan_says(self):
        import os
        shipped = os.path.join(os.path.dirname(os.path.abspath(bounded.__file__)), 'admission.json')
        with patch.object(bounded, 'ADMISSION_FILE', shipped):
            config = bounded.admission()
        self.assertEqual((config['floorMiB'], config['rampSeconds']), (3072, 120))
        self.assertEqual(config['expectedMiB'], {'zuul-nodes': 2048, 'zuul-gate': 4096, 'zuul-gate-compute': 4096, 'zuul-post': 4096})

    def test_off_without_the_file_reads_no_memory(self):
        import os
        os.remove(self.meminfo)
        machine = self.machine('zuul-nodes', 'np-check', 1)
        self.assertNotEqual(self.step(machine), machine.START)

    def test_a_pod_starts_only_while_the_host_has_its_expected_memory_above_the_floor(self):
        self.configure()
        self.free(3072 + 4096 - 1)
        gate = self.machine('zuul-gate', 'np-gate', 1)
        for _ in range(3):
            self.assertEqual(self.step(gate), gate.START)
        self.assertGreater(gate.retry_after, time.monotonic())
        self.assertEqual(self.pods['zuul-gate'], [])
        self.free(3072 + 4096)
        self.assertNotEqual(self.step(gate), gate.START)

    def test_pods_started_in_the_ramp_count_by_their_expected_peak_until_it_ends(self):
        self.configure(ramp=120)
        self.free(3072 + 2048 + 2048)
        first = self.machine('zuul-nodes', 'np-first', 1)
        self.assertNotEqual(self.step(first), first.START)
        # MemAvailable hasn't seen the first pod grow yet: it still counts by its 2048.
        second = self.machine('zuul-nodes', 'np-second', 2)
        self.free(3072 + 2048 + 2048 - 1)
        self.assertEqual(self.step(second), second.START)
        with patch.object(bounded.time, 'monotonic', return_value=time.monotonic() + 121):
            self.assertNotEqual(self.step(second), second.START)

    def test_a_quota_rejection_releases_its_ramp_reservation_and_the_retry_starts(self):
        self.configure(ramp=120)
        self.free(3072 + 2048)
        create = self.api.create_namespaced_pod.side_effect
        refusals = [api_error(403, {'reason': 'Forbidden', 'message': 'exceeded quota: node-pods'})]

        def once(ns, spec):
            if refusals:
                raise refusals.pop()
            return create(ns, spec)
        self.api.create_namespaced_pod.side_effect = once
        check = self.machine('zuul-nodes', 'np-check', 1)
        self.assertEqual(self.step(check), check.START)
        self.assertEqual(bounded._started, {})
        # The quota cleared within the ramp: the same 5120 MiB still admits the retry.
        self.assertNotEqual(self.step(check), check.START)
        self.assertIn('np-check', bounded._started)

    def test_an_uncertain_create_keeps_its_reservation_but_never_counts_it_twice(self):
        self.configure(ramp=120)
        # A 5xx, and status 0: the pinned client's ApiException for a transport failure, which
        # can come after the API server created the pod.
        for status, body in ((503, {'reason': 'ServiceUnavailable'}), (0, 'SSLError while reading the response')):
            with self.subTest(status=status):
                bounded._started.clear()
                bounded._waiting.clear()
                self.free(3072 + 2048)
                self.api.create_namespaced_pod.side_effect = api_error(status, body)
                check = self.machine('zuul-nodes', 'np-check', 1)
                with self.assertRaises(ApiException):
                    self.step(check)
                self.assertIn('np-check', bounded._started)
                config = json.load(open(self.file))
                self.assertTrue(bounded.admit('zuul-nodes', 'np-check', (True, 1, 'np-check'), config))
                self.assertFalse(bounded.admit('zuul-nodes', 'np-other', (True, 2, 'np-other'), config))

    def test_a_waiting_gate_pod_starts_before_a_waiting_check_pod_that_would_fit(self):
        self.configure()
        self.free(3072 + 2048)
        gate = self.machine('zuul-gate', 'np-gate', 2)
        check = self.machine('zuul-nodes', 'np-check', 1)
        self.assertEqual(self.step(gate), gate.START)
        self.assertEqual(self.step(check), check.START)
        self.free(3072 + 4096)
        self.assertNotEqual(self.step(gate), gate.START)
        self.assertEqual(self.step(check), check.START)

    def test_a_gate_pod_waiting_past_the_hold_no_longer_starves_check_pods(self):
        # 2026-12-01 (#2558): a busy gate always had a pod waiting, and no check pod started.
        self.configure()
        self.free(3072 + 2048)
        gate = self.machine('zuul-gate', 'np-gate', 1)
        check = self.machine('zuul-nodes', 'np-check', 2)
        start = time.monotonic()
        with patch.object(bounded.time, 'monotonic', return_value=start):
            self.assertEqual(self.step(gate), gate.START)
            self.assertEqual(self.step(check), check.START)
        # The gate pod keeps waiting (it rechecks every 5 s, so it never expires) ...
        for later in (30, 55):
            with patch.object(bounded.time, 'monotonic', return_value=start + later):
                self.assertEqual(self.step(gate), gate.START)
                self.assertEqual(self.step(check), check.START)
        # ... but after ORDER_HOLD from when it began waiting, a check pod that fits may start.
        with patch.object(bounded.time, 'monotonic', return_value=start + bounded.ORDER_HOLD + 1):
            self.assertEqual(self.step(gate), gate.START)
            self.assertNotEqual(self.step(check), check.START)
        self.assertEqual([p.name for p in self.pods['zuul-nodes']], ['np-check'])

    def test_successive_gate_waiters_cannot_renew_a_check_pods_hold(self):
        # Review of #2668: a new gate waiter every 55 s must not keep one check pod waiting for ever.
        self.configure()
        self.free(3072 + 2048)
        check = self.machine('zuul-nodes', 'np-check', 100)
        start = time.monotonic()
        gates = []
        for t in range(0, 600, 5):
            with patch.object(bounded.time, 'monotonic', return_value=start + t):
                if t % 55 == 0:
                    gates.append(self.machine('zuul-gate', f'np-gate-{t}', t))
                for gate in gates:
                    self.assertEqual(self.step(gate), gate.START)
                state = self.step(check)
                if state != check.START:
                    break
        # It started once it had waited ORDER_HOLD itself (rechecked every 5 s), while gate pods kept arriving.
        self.assertGreaterEqual(t, bounded.ORDER_HOLD)
        self.assertLessEqual(t, bounded.ORDER_HOLD + 5)
        self.assertEqual([p.name for p in self.pods['zuul-nodes']], ['np-check'])

    def test_older_requests_go_first_within_a_class_and_gone_waiters_expire(self):
        self.configure(check=1024)
        self.free(3072 + 512)
        older = self.machine('zuul-nodes', 'np-older', 1)
        newer = self.machine('zuul-nodes', 'np-newer', 2)
        self.assertEqual(self.step(older), older.START)
        self.free(3072 + 1024)
        self.assertEqual(self.step(newer), newer.START)
        with patch.object(bounded.time, 'monotonic', return_value=time.monotonic() + bounded.WAITER_EXPIRY + 1):
            self.assertNotEqual(self.step(newer), newer.START)

    def test_a_restarted_launcher_adopts_its_pod_before_any_admission(self):
        self.configure()
        self.free(0)
        tags = {'zuul_node_uuid': 'np-check'}
        self.pods['zuul-nodes'].append(S(name='np-check', labels=tags))
        gate = self.machine('zuul-gate', 'np-gate', 1)
        self.assertEqual(self.step(gate), gate.START)
        check = self.machine('zuul-nodes', 'np-check', 2, tags=tags)
        self.assertNotEqual(self.step(check), check.START)
        check.endpoint.core_client.create_namespaced_pod.assert_not_called()
        self.assertNotIn('np-check', bounded._waiting)

    def test_an_existing_pod_of_another_node_is_a_collision(self):
        self.configure()
        self.pods['zuul-nodes'].append(S(name='np-check', labels={'zuul_node_uuid': 'someone-else'}))
        check = self.machine('zuul-nodes', 'np-check', 1, tags={'zuul_node_uuid': 'np-check'})
        with self.assertRaisesRegex(ValueError, 'collision'):
            self.step(check)

    def test_invalid_configuration_and_an_unreadable_meminfo_fail_visibly(self):
        for config in ({'floorMiB': 3072, 'rampSeconds': 120, 'expectedMiB': {'zuul-nodes': 2048}},
                       {'floorMiB': '3G', 'rampSeconds': 120, 'expectedMiB': {ns: 1 for ns in bounded.NAMESPACES}},
                       {'floorMiB': 0, 'rampSeconds': 0, 'expectedMiB': {ns: 1 for ns in bounded.NAMESPACES}}, {}):
            with self.subTest(config=config):
                with open(self.file, 'w', encoding='utf-8') as out:
                    json.dump(config, out)
                with self.assertRaises(ValueError):
                    self.step(self.machine('zuul-nodes', 'np-check', 1))
        self.configure()
        with open(self.meminfo, 'w', encoding='ascii') as out:
            out.write('MemTotal: 32227768 kB\n')
        with self.assertRaisesRegex(ValueError, 'no MemAvailable'):
            self.step(self.machine('zuul-nodes', 'np-check', 1))
        self.api.create_namespaced_pod.assert_not_called()


class JobSlots(unittest.TestCase):
    """#2626: a job pod that requests aid.ci/job-slot starts only while a node it may land on has one free;
    ci/zuul/two-hosts.md, "Job slots"."""

    TAINT = S(key='aid.ci/control', value='true', effect='NoSchedule')
    TOLERATION = {'key': 'aid.ci/control', 'operator': 'Equal', 'value': 'true', 'effect': 'NoSchedule'}

    def setUp(self):
        for registry in (bounded._waiting, bounded._started):
            registry.clear()
            self.addCleanup(registry.clear)
        patcher = patch.object(bounded, 'ADMISSION_FILE', '/nonexistent/admission.json')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.nodes = []
        self.pods = {ns: [] for ns in bounded.NAMESPACES}
        self.api = Mock()
        self.api.api_client = ApiClient()
        self.api.list_node.side_effect = lambda: S(items=list(self.nodes))
        self.api.list_namespaced_pod.side_effect = lambda ns: S(items=list(self.pods[ns]))

        def create(ns, spec):
            self.pods[ns].append(self.job(spec['metadata']['name'], None, labels=spec['metadata']['labels']))

        def read(name, ns):
            for existing in self.pods[ns]:
                if existing.metadata.name == name:
                    return pod(name, labels=existing.metadata.labels)
            raise api_error(404, {'reason': 'NotFound'})
        self.api.create_namespaced_pod.side_effect = create
        self.api.read_namespaced_pod.side_effect = read

    def node(self, name, slots, labels=None, taints=None, ready=True, unschedulable=False):
        self.nodes.append(S(metadata=S(name=name, labels=labels or {}),
                            spec=S(unschedulable=unschedulable, taints=taints),
                            status=S(allocatable={bounded.JOB_SLOT: str(slots)} if slots is not None else {},
                                     conditions=[S(type='Ready', status='True' if ready else 'False')])))

    @staticmethod
    def job(name, node_name, phase='Pending', slots='1', labels=None):
        limits = {bounded.JOB_SLOT: slots} if slots else {}
        return S(metadata=S(name=name, labels=labels or {}), spec=S(node_name=node_name, containers=[
            S(resources=S(limits=limits, requests=None))]), status=S(phase=phase))

    def machine(self, ns='zuul-nodes', name='np-job', slots='1', selector=None, tolerate=True):
        resources = {'limits': {bounded.JOB_SLOT: slots}} if slots else {}
        spec = {'restartPolicy': 'Never', 'containers': [
            {'name': 'node', 'image': 'registry/node@sha256:' + 'a' * 64, 'resources': resources}]}
        if tolerate:
            spec['tolerations'] = [self.TOLERATION]
        if selector:
            spec['nodeSelector'] = selector
        api = Mock(wraps=self.api)
        api.api_client = self.api.api_client
        api.read_namespaced_pod_template.return_value = S(template={'metadata': {'labels': {}}, 'spec': spec})
        node = S(uuid=name, create_state={}, delete_state={}, kubernetes_namespace_id=None, tags={'n': name},
                 request_time=1, updateFromInstance=Mock())
        endpoint = S(connection=S(connection_config={'namespace': ns}), core_client=api)
        return bounded.Create(endpoint, node, name, S(kind='pod'), None, S(connection_type='ssh'), None)

    def created(self):
        return [p.metadata.name for ns in bounded.NAMESPACES for p in self.pods[ns]]

    def step(self, machine):
        machine.retry_after = 0
        machine.advance()
        return machine.state

    def test_a_template_without_a_slot_reads_no_node(self):
        self.step(self.machine(slots=None))
        self.api.list_node.assert_not_called()
        self.assertEqual(self.created(), ['np-job'])

    def test_waits_in_start_while_every_slot_is_taken_and_starts_when_one_frees(self):
        self.node('ci-minipc', 1, taints=[self.TAINT])
        self.node('ci-thunderbox', 1)
        self.pods['zuul-gate-compute'].append(self.job('busy-1', 'ci-minipc', 'Running'))
        self.pods['zuul-post'].append(self.job('busy-2', 'ci-thunderbox', 'Running'))
        waiting = self.machine()
        self.assertEqual(self.step(waiting), bounded.Create.START)
        self.assertEqual(sorted(self.created()), ['busy-1', 'busy-2'])
        self.pods['zuul-post'][0].status.phase = 'Succeeded'
        self.assertNotEqual(self.step(waiting), bounded.Create.START)
        self.assertIn('np-job', self.created())

    def test_a_pod_created_and_not_yet_placed_holds_a_slot(self):
        self.node('ci-minipc', 1, taints=[self.TAINT])
        first, second = self.machine(name='np-first'), self.machine(name='np-second')
        self.assertNotEqual(self.step(first), bounded.Create.START)
        self.assertEqual(self.step(second), bounded.Create.START)
        self.assertEqual(self.created(), ['np-first'])

    def test_a_capacity_pod_counts_only_the_nodes_it_selects(self):
        self.node('ci-minipc', 1, labels={'aid.ci/control': 'true'}, taints=[self.TAINT])
        self.node('ci-thunderbox', 1, labels={'aid.ci/capacity': 'true'})
        self.pods['zuul-nodes'].append(self.job('check', 'ci-thunderbox', 'Running'))
        image = self.machine('zuul-gate', 'np-image', selector={'aid.ci/capacity': 'true'}, tolerate=False)
        self.assertEqual(self.step(image), bounded.Create.START)
        check = self.machine('zuul-nodes', 'np-check')
        self.assertNotEqual(self.step(check), bounded.Create.START)

    def test_an_untolerated_taint_a_down_or_cordoned_node_and_a_node_without_slots_give_none(self):
        self.node('tainted', 1, taints=[self.TAINT])
        self.node('down', 1, ready=False)
        self.node('cordoned', 1, unschedulable=True)
        self.node('no-slots', None)
        self.assertEqual(self.step(self.machine(tolerate=False)), bounded.Create.START)
        self.assertEqual(self.created(), [])
        # Tolerating the taint, it gets the tainted node's one slot; the others still give none.
        self.assertNotEqual(self.step(self.machine(name='np-tolerating')), bounded.Create.START)
        self.assertEqual(self.step(self.machine(name='np-other')), bounded.Create.START)
        self.assertEqual(self.created(), ['np-tolerating'])

    def test_ended_pods_and_pods_without_a_slot_free_nothing_and_take_nothing(self):
        self.node('ci-thunderbox', 2)
        self.pods['zuul-nodes'] += [self.job('done', 'ci-thunderbox', 'Failed'), self.job('old', 'ci-thunderbox', 'Running', slots=None)]
        self.pods['zuul-gate'].append(self.job('one', 'ci-thunderbox', 'Running'))
        self.assertNotEqual(self.step(self.machine()), bounded.Create.START)
        self.assertEqual(self.step(self.machine(name='np-third')), bounded.Create.START)

    def test_a_retry_adopts_its_own_pod_before_counting_slots(self):
        self.node('ci-minipc', 1, taints=[self.TAINT])
        self.pods['zuul-nodes'].append(self.job('np-job', 'ci-minipc', 'Running', labels={'n': 'np-job'}))
        self.assertNotEqual(self.step(self.machine()), bounded.Create.START)
        self.api.create_namespaced_pod.assert_not_called()


class LostNode(unittest.TestCase):
    """#2626: a job pod being deleted on a node that stopped answering is deleted at once after a bound, so it frees
    Zuul's quota and the node's slot; deploy/ci/placement.json's jobNodeLost."""

    def setUp(self):
        from datetime import datetime, timedelta, timezone
        self.now, self.delta = datetime.now(timezone.utc), timedelta
        self.api = Mock()
        self.endpoint = S(connection=S(connection_config={'namespace': 'zuul-nodes'}), core_client=self.api)
        self.node = S(uuid='0123456789abcdef', delete_state={}, kubernetes_namespace_id='np-lost')

    def deleting(self, seconds_ago, node_name='ci-thunderbox'):
        return S(metadata=S(name='np-lost', deletion_timestamp=self.now - self.delta(seconds=seconds_ago)),
                 spec=S(node_name=node_name), status=S(phase='Running'))

    def node_ready(self, ready):
        self.api.read_node.return_value = S(status=S(conditions=[S(type='Ready', status='True' if ready else 'Unknown')]))

    def test_the_bound_matches_placement_json(self):
        import os
        here = os.path.dirname(os.path.abspath(bounded.__file__))
        path = os.path.join(here, '..', '..', '..', 'ci', 'placement.json')
        if not os.path.exists(path):
            self.skipTest('placement.json is not beside this copy (the test bed mounts the launcher folder alone)')
        with open(path, encoding='utf-8') as source:
            self.assertEqual(json.load(source)['jobNodeLost']['forceDeleteAfterSeconds'], bounded.FORCE_DELETE_AFTER)

    def test_a_pod_stuck_on_a_lost_node_is_deleted_at_once_after_the_bound(self):
        self.api.read_namespaced_pod.return_value = self.deleting(bounded.FORCE_DELETE_AFTER + 5)
        self.node_ready(False)
        machine = bounded.Delete(self.endpoint, self.node, None)
        machine.advance()
        self.assertFalse(machine.complete)
        self.assertEqual(self.api.delete_namespaced_pod.call_args_list[-1].kwargs, {'grace_period_seconds': 0})
        self.api.read_namespaced_pod.side_effect = api_error(404, {'reason': 'NotFound'})
        machine.advance()
        self.assertTrue(machine.complete)

    def test_a_gone_node_counts_as_lost(self):
        self.api.read_namespaced_pod.return_value = self.deleting(bounded.FORCE_DELETE_AFTER + 5)
        self.api.read_node.side_effect = api_error(404, {'reason': 'NotFound'})
        bounded.Delete(self.endpoint, self.node, None).advance()
        self.assertEqual(self.api.delete_namespaced_pod.call_args_list[-1].kwargs, {'grace_period_seconds': 0})

    def test_within_the_bound_or_on_a_ready_node_it_waits_for_the_kubelet(self):
        for seconds_ago, ready in ((bounded.FORCE_DELETE_AFTER - 5, False), (bounded.FORCE_DELETE_AFTER + 5, True)):
            with self.subTest(seconds_ago=seconds_ago, ready=ready):
                self.api.reset_mock()
                self.api.read_namespaced_pod.return_value = self.deleting(seconds_ago)
                self.node_ready(ready)
                bounded.Delete(self.endpoint, self.node, None).advance()
                self.api.delete_namespaced_pod.assert_called_once_with('np-lost', 'zuul-nodes')

    def test_a_pod_never_placed_is_never_forced(self):
        self.api.read_namespaced_pod.return_value = self.deleting(bounded.FORCE_DELETE_AFTER + 5, node_name=None)
        bounded.Delete(self.endpoint, self.node, None).advance()
        self.api.read_node.assert_not_called()
        self.api.delete_namespaced_pod.assert_called_once_with('np-lost', 'zuul-nodes')

if __name__ == '__main__':
    unittest.main(verbosity=2)
