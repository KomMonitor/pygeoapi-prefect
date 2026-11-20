"""Real manager methods with a controlled Prefect transport, no live services."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock, AsyncMock
import uuid

from flask import Flask, g
from prefect.states import Completed, Scheduled
from pygeoapi.process.base import JobNotFoundError
from pygeoapi_prefect.process.base import ScheduleNotFoundError
from pygeoapi_prefect import manager as module
from pygeoapi_prefect.schemas import ProcessExecutionMode, ExecuteRequest


class OwnerPolicy:
    def bind(self, process_id, execution_request, schedule=False):
        execution_request.properties = {'user_id': g.user_id, 'access': {'owner': g.user_id}}

    def authorize(self, parameters, identifier, state=None, schedule=False):
        if parameters['execution_request']['properties']['user_id'] != g.user_id:
            raise (ScheduleNotFoundError if schedule else JobNotFoundError)()


def run_record(owner='A', job='one'):
    return NS(name='pygeoapi_job_' + job, flow_id='flow',
              parameters={'execution_request': {'properties': {'user_id': owner}}},
              state_type=module.StateType.COMPLETED, state=Completed(),
              created=None, start_time=None, end_time=None)


class ManagerAccessTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.context = self.app.test_request_context()
        self.context.push()
        g.user_id = 'B'
        self.manager = object.__new__(module.PrefectManager)
        self.manager.access_policy = OwnerPolicy()
        self.manager.result_serializer = 'json'
        self.manager.result_storage = NS(basepath='/tmp/results')

    def tearDown(self):
        self.context.pop()

    def test_foreign_job_is_hidden_before_state_result(self):
        record = run_record()
        record.state = Mock(message='private')
        record.state.result.return_value = {}
        with patch.object(module, '_get_prefect_flow_run', new=Mock()), \
             patch.object(module.anyio, 'run', return_value=(record, NS(name='single_export'))):
            with self.assertRaises(JobNotFoundError):
                self.manager.get_job_internal('one', include_output=True)
        record.state.result.assert_not_called()

    def test_foreign_schedule_trigger_is_hidden_before_effect(self):
        trigger = Mock(return_value=run_record(job='triggered'))
        async def transport(fn, *args):
            return None
        def call(fn, *args):
            if fn is module._get_prefect_deployment:
                return NS(parameters=run_record().parameters), NS(name='single_export'), []
            return trigger()
        with patch.object(module.anyio, 'run', side_effect=call):
            with self.assertRaises(ScheduleNotFoundError):
                self.manager.trigger_flow_from_schedule('schedule')
        trigger.assert_not_called()

    def test_verified_A_overrides_claimed_B(self):
        g.user_id = 'A'
        with patch.object(self.manager, '_execute', return_value=('id', 'text/plain', {}, module.JobStatus.successful, {})) as execute:
            self.manager.execute_process('SingleExport', {'user_id': 'B', 'properties': {'value': {'user_id': 'B'}}})
        request = execute.call_args.kwargs['execution_request']
        self.assertEqual(request.properties['user_id'], 'A')

    def test_foreign_list_filtered_before_count_and_pagination(self):
        def call(fn, *args):
            if fn is module._get_prefect_flow_runs:
                return [run_record('A'), run_record('B', 'own')]
            return NS(name='single_export')
        with patch.object(module.anyio, 'run', side_effect=call):
            jobs = self.manager.get_jobs(limit=1, offset=0)
        self.assertEqual(jobs['numberMatched'], 1)
        self.assertEqual([j['identifier'] for j in jobs['jobs']], ['own'])

    def test_deployment_sync_unwraps_state_and_async_does_not_load(self):
        processor = NS(deployment_info=NS(name='local'), process_description=NS(id='single_export'))
        state = Mock()
        state.result.return_value = {'results': [], 'providers': {}}
        deployed = module.FlowRun(flow_id=__import__('uuid').uuid4(), name='pygeoapi_job_one',
                                  state=Completed(data={'results': [], 'providers': {}}))
        with patch.object(module, 'run_deployment', return_value=deployed), \
             patch.object(self.manager, '_load_flow_outputs', return_value=([b'ok'], ['text/plain'])) as load:
            result = self.manager._execute_prefect_processor('one', processor, ProcessExecutionMode.sync_execute, ExecuteRequest(inputs={}))
            self.assertEqual(result[1], b'ok')
            self.assertIsInstance(load.call_args.args[0], dict)
            load.reset_mock()
            result = self.manager._execute_prefect_processor('two', processor, ProcessExecutionMode.async_execute, ExecuteRequest(inputs={}))
            self.assertEqual(result[2], module.JobStatus.accepted)
            load.assert_not_called()

    def test_sync_without_deployment_uses_dict_result(self):
        class Processor:
            deployment_info = None
            process_flow = Mock(return_value={'providers': {}, 'results': []})
        Processor.process_flow.with_options.return_value = Mock(return_value={'providers': {}, 'results': []})
        with patch.object(self.manager, '_load_flow_outputs', return_value=([b'local'], ['text/plain'])) as load:
            result = self.manager._execute_prefect_processor('local', Processor(), ProcessExecutionMode.sync_execute, ExecuteRequest(inputs={}))
        self.assertEqual(result[1], b'local')
        self.assertIsInstance(load.call_args.args[0], dict)
        self.assertEqual(Processor.process_flow.with_options.call_args.kwargs['flow_run_name'], 'pygeoapi_job_local')

    def test_schedule_deployment_preserves_binding_and_does_not_build_or_push(self):
        class Processor:
            process_flow = Mock()
        execution = ExecuteRequest(inputs={'execution_interval': {'value': {'cron': '0 0 * * *'}}},
                                   properties={'user_id': 'A', 'access': {'owner': 'A'}})
        self.manager._schedule_prefect_processor('schedule', Processor(), execution)
        kwargs = Processor.process_flow.with_options.return_value.from_source.return_value.deploy.call_args.kwargs
        self.assertFalse(kwargs['build'])
        self.assertFalse(kwargs['push'])
        self.assertEqual(kwargs['parameters']['job_id'], '')
        self.assertEqual(kwargs['parameters']['execution_request']['properties']['schedule_id'], 'schedule')
        self.assertEqual(kwargs['name'], 'pygeoapi_schedule_schedule')

    def test_actual_trigger_adapter_assigns_matching_job_and_flow_name(self):
        client = Mock()
        client.read_deployments = AsyncMock(return_value=[NS(id=uuid.uuid4())])
        async def create(deployment_id, **kwargs):
            return module.FlowRun(flow_id=uuid.uuid4(), name=kwargs['name'], parameters=kwargs['parameters'])
        client.create_flow_run_from_deployment = AsyncMock(side_effect=create)
        context = Mock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
        with patch.object(module, 'get_client', return_value=context):
            result = module.anyio.run(module._trigger_prefect_flow_run_for_deployment, 'pygeoapi_schedule_schedule')
        self.assertEqual(result.name, 'pygeoapi_job_' + result.parameters['job_id'])

    def test_queued_automatic_schedule_uses_real_run_id_before_renaming(self):
        identifier = uuid.uuid4()
        record = module.FlowRun(id=identifier, flow_id=uuid.uuid4(), name='automatic-name', state=Scheduled(),
                                state_type=module.StateType.SCHEDULED,
                                parameters={'job_id': '', 'execution_request': {'properties': {'user_id': 'B'}}})
        client = Mock(read_flow_runs=AsyncMock(return_value=[]), read_flow_run=AsyncMock(return_value=record),
                      read_flow=AsyncMock(return_value=NS(name='single_export')))
        context = Mock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
        with patch.object(module, 'get_client', return_value=context):
            result = self.manager.get_job_internal(str(identifier))
        self.assertEqual(result.job_id, str(identifier))
        self.assertEqual(result.status, module.JobStatus.accepted)

    def test_prefect_pages_are_all_collected_before_authorized_count(self):
        reader = AsyncMock(side_effect=[list(range(100)), [100]])
        result = module.anyio.run(lambda: module._read_all(reader))
        self.assertEqual(len(result), 101)
        self.assertEqual([call.kwargs['offset'] for call in reader.call_args_list], [0, 100])

    def test_real_flow_options_are_per_job_and_leave_shared_flow_unchanged(self):
        @module.flow(name='controlled', flow_run_name='original')
        def process_flow(job_id, execution_request):
            return {'results': [], 'providers': {}}
        original = process_flow.flow_run_name
        class Processor:
            deployment_info = None
        Processor.process_flow = process_flow
        local = NS(basepath='/tmp/results')
        self.manager.result_storage = module.LocalFileSystem(basepath=local.basepath)
        with patch.object(module, 'flow', wraps=module.flow), \
             patch.object(type(process_flow), '__call__', return_value={'results': [], 'providers': {}}), \
             patch.object(self.manager, '_load_flow_outputs', return_value=([b'ok'], ['text/plain'])):
            self.manager._execute_prefect_processor('first', Processor(), ProcessExecutionMode.sync_execute, ExecuteRequest(inputs={}))
            self.manager._execute_prefect_processor('second', Processor(), ProcessExecutionMode.sync_execute, ExecuteRequest(inputs={}))
        self.assertEqual(process_flow.flow_run_name, original)


if __name__ == '__main__':
    unittest.main()
