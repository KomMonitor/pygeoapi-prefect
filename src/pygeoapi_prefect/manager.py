"""pygeoapi process manager based on Prefect."""

import json
import logging
import uuid
import inspect
import os
import shutil
from typing import (
    Any,
    Optional,
    Dict, Tuple
)

import anyio
import httpx
from flask import g
from pathlib import Path
from prefect import flow
from prefect.client.orchestration import get_client
from prefect.client.schemas import FlowRun
from prefect.blocks.core import Block
from prefect.deployments import run_deployment
from prefect.exceptions import MissingResult, UnfinishedRun, ObjectNotFound
from prefect.filesystems import LocalFileSystem
from prefect.server.schemas import filters
from prefect.server.schemas import sorting
from prefect.server.schemas.core import Flow
from prefect.server.schemas.states import StateType
from prefect.task_runners import ConcurrentTaskRunner

from pygeoapi.process.base import (
    BaseProcessor,
    ProcessorExecuteError,
    JobResultNotFoundError,
    JobNotFoundError,
    JobError
)
from pygeoapi.process.manager.base import BaseManager
from pygeoapi.util import JobStatus, RequestedResponse, Subscriber

from pygeoapi_prefect.utils import get_storage
from pygeoapi_prefect.process.base import BasePrefectProcessor, ScheduleNotFoundError
from pygeoapi_prefect.schemas import (
    ExecuteRequest,
    JobStatusInfoInternal,
    ScheduleStatusInfoInternal,
    ProcessExecutionMode,
    OutputExecutionResultInternal,
    RequestedProcessExecutionMode,
)

from prefect.client.schemas.responses import DeploymentResponse

logger = logging.getLogger(__name__)

PAGINATION_ENABLED = os.getenv('PREFECT_PAGINATION_ENABLED', False)
FLOW_RUN_NAME_PREFIX = "pygeoapi_job_"
DEPLOY_NAME_PREFIX = "pygeoapi_schedule_"
STATE_MAP = {
    StateType.SCHEDULED: JobStatus.accepted,
    StateType.PENDING: JobStatus.accepted,
    StateType.RUNNING: JobStatus.running,
    StateType.COMPLETED: JobStatus.successful,
    StateType.FAILED: JobStatus.failed,
    StateType.CANCELLED: JobStatus.dismissed,
    StateType.CRASHED: JobStatus.failed,
    StateType.PAUSED: JobStatus.accepted,
    StateType.CANCELLING: JobStatus.dismissed,
}


def _flow_run_job_id(run):
    assigned = run.parameters.get('job_id')
    if assigned:
        return str(assigned)
    if run.name.startswith(FLOW_RUN_NAME_PREFIX):
        return run.name.removeprefix(FLOW_RUN_NAME_PREFIX)
    return str(run.id)


def _external_output(mime_type, output):
    # pygeoapi serializes JSON itself. Passing JSON bytes would double encode it.
    if mime_type == 'application/json' and isinstance(output, (bytes, str)):
        return json.loads(output)
    return output


class PrefectManager(BaseManager):
    """Prefect-powered pygeoapi manager.

    This manager equates pygeoapi jobs with prefect flow runs.

    Although flow runs have a `flow_run_id`, which could be used as the
    pygeoapi `job_id`, this manager does not use them and instead relies on
    setting a flow run's `name` and use that as the equivalent to the pygeoapi
    job id.
    """
    _flow_run_name_prefix = FLOW_RUN_NAME_PREFIX
    _deploy_name_prefix = DEPLOY_NAME_PREFIX
    prefect_state_map = STATE_MAP

    def __init__(self, manager_def: dict):
        super().__init__(manager_def)
        self.access_policy = None
        self.is_async = True
        if self.connection is not None:
            result_storage = self.connection.get('result_storage', f'file://{Path.home()}/.prefect/storage')
            if result_storage.startswith('file://'):
                self.result_storage = LocalFileSystem(basepath=result_storage.removeprefix('file://'))
            else:
                self.result_storage = Block.load(result_storage)
            self.result_serializer = self.connection.get('result_serializer', 'json')
        else:
            self.result_storage = LocalFileSystem(basepath=f'{Path.home()}/.prefect/storage')
            self.result_serializer = 'json'
        if self.output_dir is None:
            self.output_dir = self.result_storage
        else:
            if str(self.output_dir).startswith('file://'):
                self.output_dir = LocalFileSystem(basepath=str(self.output_dir).removeprefix('file://'))
            else:
                self.output_dir = Block.load(self.output_dir)
            logger.warning("The job manager's 'output_dir' is only used for outputs from plain pygeoapi processes "
                           "and ignored for prefect processes. For prefect processes, output must be handled by "
                           "the flow itself.")

    def _authorize(self, record, identifier, schedule=False):
        policy = getattr(self, 'access_policy', None)
        if policy is not None:
            policy.authorize(record.parameters, identifier,
                             state=getattr(record, 'state_type', None), schedule=schedule)

    def _visible(self, record, identifier, schedule=False):
        try:
            self._authorize(record, identifier, schedule)
            return True
        except (JobNotFoundError, ScheduleNotFoundError):
            return False

    def add_job(self, job_metadata: dict) -> str:
        """Add a job.

        This method is part of the ``pygeoapi.BaseManager`` API. However, in
        the context of prefect we do not need it.
        """
        raise NotImplementedError

    def update_job(self, job_id: str, update_dict: dict) -> bool:
        """Update an existing job.

        This method is part of the ``pygeoapi.BaseManager`` API. However, in
        the context of prefect we do not need it.
        """
        raise NotImplementedError

    def get_jobs(
            self,
            type_: list[str] | None = None,
            process_id: list[str] | None = None,
            status: list[JobStatus] | None = None,
            date_time: str | None = None,
            min_duration_seconds: int | None = None,
            max_duration_seconds: int | None = None,
            limit: int | None = None,
            offset: int | None = None,
    ) -> list[JobStatusInfoInternal]:
        """Get a list of jobs, optionally filtered by relevant parameters.

        Job list filters are not implemented in pygeoapi yet though, so for
        the moment it is not possible to use them for filtering jobs.
        """
        if status is not None:
            prefect_states = []
            for s in status:
                for k, v in STATE_MAP.items():
                    if s == v:
                        prefect_states.append(k)
        else:
            prefect_states = [
                StateType.SCHEDULED,
                StateType.PENDING,
                StateType.PAUSED,
                StateType.RUNNING,
                StateType.COMPLETED,
                StateType.CRASHED,
                StateType.CANCELLED,
                StateType.CANCELLING,
                StateType.FAILED
            ]
        try:
            flow_runs = anyio.run(
                _get_prefect_flow_runs, prefect_states, self._flow_run_name_prefix
            )
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            flow_runs = []

        flow_runs = [run for run in flow_runs if self._visible(run, _flow_run_job_id(run))]
        number_matched = len(flow_runs)
        if offset:
            flow_runs = flow_runs[offset:]
        if limit is not None:
            flow_runs = flow_runs[:limit]
        seen_flows = {}
        jobs = []

        for flow_run in flow_runs:
            if flow_run.flow_id not in seen_flows:
                flow = anyio.run(_get_prefect_flow, flow_run.flow_id)
                seen_flows[flow_run.flow_id] = flow
            job_status = self._flow_run_to_job_status(
                flow_run, seen_flows[flow_run.flow_id], include_output=False
            )
            jobs.append(self._job_status_to_external(job_status))

        return {
            'jobs': jobs,
            'numberMatched': number_matched
        }

    def get_schedules(
            self,
            type_: list[str] | None = None,
            process_id: list[str] | None = None,
            status: list[JobStatus] | None = None,
            date_time: str | None = None,
            min_duration_seconds: int | None = None,
            max_duration_seconds: int | None = None,
            limit: int | None = 10,
            offset: int | None = 0,
    ) -> list[JobStatusInfoInternal]:
        """Get a list of schedules, optionally filtered by relevant parameters.
        """
        if status is not None:
            prefect_states = []
            for k, v in self.prefect_state_map.items():
                if status == v:
                    prefect_states.append(k)
        else:
            prefect_states = [
                StateType.RUNNING,
                StateType.COMPLETED,
                StateType.CRASHED,
                StateType.CANCELLED,
                StateType.CANCELLING
            ]
        try:
            deployments = anyio.run(
                _get_prefect_deployments,self._deploy_name_prefix
            )
        except httpx.ConnectError as err:
            logger.error(f"Could not connect to prefect server: {str(err)}")
            deployments = []

        schedules = []
        for deployment in deployments:
            if not self._visible(deployment, self._deploy_name_to_schedule_id(deployment.name), schedule=True):
                continue
            flow = anyio.run(_get_prefect_flow, deployment.flow_id)
            flow_runs = anyio.run(_get_prefect_flow_runs_for_deployment, deployment.name)

            deployment_status = self._deployment_to_schedule_status(deployment, flow, flow_runs)
            schedules.append(self._schedule_status_to_external(deployment_status))
        return {
            'schedules': schedules[offset:offset + limit] if limit is not None else schedules[offset:],
            'numberMatched': len(schedules)
        }

    def _schedule_id_to_deploy_name(self, job_id: str) -> str:
        """Convert input scheduling id onto corresponding prefect deploy name."""
        return f"{self._deploy_name_prefix}{job_id}"

    def _deploy_name_to_schedule_id(self, deploy_name: str) -> str:
        """Convert input deployment name onto corresponding pygeoapi scheduling id."""
        return deploy_name.replace(self._deploy_name_prefix, "")

    def _job_id_to_flow_run_name(self, job_id: str) -> str:
        """Convert input job_id onto corresponding prefect flow_run name."""
        return f"{self._flow_run_name_prefix}{job_id}"

    def _flow_run_name_to_job_id(self, flow_run_name: str) -> str:
        """Convert input flow_run name onto corresponding pygeoapi job_id."""
        return flow_run_name.replace(self._flow_run_name_prefix, "")

    def _job_status_to_external(self, internal: JobStatusInfoInternal) -> Dict:
        """Convert from JobStatusInfoInternal to pygeoapi dict format"""

        if internal.generated_outputs is None:
            generated_outputs = [None]
            mime_types = [None]
        else:
            generated_outputs, mime_types = self._load_flow_outputs(internal.generated_outputs, internal.job_id)
        return {
            'process_id': internal.process_id,
            'identifier': internal.job_id,
            'status': internal.status.value,
            'message': internal.message,
            'progress': internal.progress,
            'parameters': {
                "negotiated_execution_mode": internal.negotiated_execution_mode.value
                if internal.negotiated_execution_mode is not None else "undefined",
                "generated_outputs": generated_outputs[0] if generated_outputs else None,
                "requested_response_type": internal.requested_response_type.value
                if internal.requested_response_type is not None else "undefined",
            },
            "mimetype": mime_types[0] if mime_types else None,
            'job_start_datetime': internal.started,
            'job_end_datetime': internal.finished
        }

    def get_job_internal(self, job_id: str, include_output=False) -> JobStatusInfoInternal:
        """Get job details."""
        flow_run_name = self._job_id_to_flow_run_name(job_id)
        try:
            flow_run_details = anyio.run(_get_prefect_flow_run, flow_run_name)
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            flow_run_details = None

        if flow_run_details is None:
            raise JobNotFoundError()
        else:
            flow_run, prefect_flow = flow_run_details
            return self._flow_run_to_job_status(flow_run, prefect_flow, include_output=include_output)

    def get_job(self, job_id: str) -> Dict:
        return self._job_status_to_external(self.get_job_internal(job_id))

    def _schedule_status_to_external(self, internal: ScheduleStatusInfoInternal) -> Dict:
        """Convert from ScheduleStatusInfoInternal to pygeoapi dict format"""
        return {
            'process_id': internal.process_id,
            'schedule_id': internal.schedule_id,
            'job_ids': internal.job_ids,
            'user_id': internal.user_id,
            'created': internal.created,
            'updated': internal.updated,
            'status': internal.status,
            'active': internal.active,
            'cron': internal.cron,
            'inputs': internal.inputs
        }

    def get_schedule_internal(self, schedule_id: str) -> ScheduleStatusInfoInternal:
        """Get job details."""
        deploy_name = self._schedule_id_to_deploy_name(schedule_id)
        try:
            deploy_details = anyio.run(_get_prefect_deployment, deploy_name)
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            deploy_details = None

        if deploy_details is None:
            raise ScheduleNotFoundError()
        else:
            deployment, prefect_flow, flow_runs = deploy_details
            self._authorize(deployment, schedule_id, schedule=True)
            return self._deployment_to_schedule_status(deployment, prefect_flow, flow_runs)

    def get_schedule(self, job_id: str) -> Dict:
        return self._schedule_status_to_external(self.get_schedule_internal(job_id))

    def delete_schedule(  # type: ignore [empty-body]
            self, schedule_id: str
    ) -> bool:
        """Delete a schedule."""
        self.get_schedule_internal(schedule_id)
        deploy_name = self._schedule_id_to_deploy_name(schedule_id)

        try:
            deployment = anyio.run(_delete_prefect_deployment, deploy_name)
        except ObjectNotFound as err:
            raise ScheduleNotFoundError()
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            return False
        else:
            if deployment is None:
                raise ScheduleNotFoundError()
            else:
                return True
            
    def trigger_flow_from_schedule(  # type: ignore [empty-body]
            self, schedule_id: str
    ) -> str:
        """Trigger a flow run for schedule."""
        self.get_schedule_internal(schedule_id)
        deploy_name = self._schedule_id_to_deploy_name(schedule_id)

        try:
            flow_run = anyio.run(_trigger_prefect_flow_run_for_deployment, deploy_name)
            job_id = _flow_run_job_id(flow_run)
        except ObjectNotFound as err:
            raise ScheduleNotFoundError()
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            return False
        else:
            if flow_run is None:
                raise ScheduleNotFoundError()
            else:
                return job_id

    def delete_job(  # type: ignore [empty-body]
            self, job_id: str
    ) -> bool:
        """Delete a flow run."""
        flow_run_name = self._job_id_to_flow_run_name(job_id)

        job = self.get_job_internal(job_id, include_output=True)
        policy = getattr(self, 'access_policy', None)
        if policy is not None and hasattr(policy, 'authorize_deletion'):
            policy.authorize_deletion(job_id, job.execution_properties)
        if job.generated_outputs:
            if policy is not None:
                # Validate all descriptors before deleting any directory.
                self._load_flow_outputs(job.generated_outputs, job_id)
            if not delete_flow_outputs(job.generated_outputs, job_id=job_id):
                return False

        try:
            flow = anyio.run(_delete_prefect_flow_run, flow_run_name)
        except ObjectNotFound as err:
            raise JobNotFoundError()
        except httpx.ConnectError as err:
            # TODO: would be more explicit to raise an exception,
            #  but pygeoapi is not able to handle this yet
            logger.error(f"Could not connect to prefect server: {str(err)}")
            return False
        else:
            if flow is None:
                raise JobNotFoundError()
            else:
                return True

    def _select_execution_mode(
            self,
            requested: Optional[RequestedProcessExecutionMode],
            processor: BaseProcessor
    ) -> tuple[ProcessExecutionMode, dict[str, str]]:
        """Select the execution mode to be employed

        The execution mode to use depends on a number of factors:

        - what mode, if any, was requested by the client?
        - does the process support sync and async execution modes?
        - does the process manager support sync and async modes?
        """
        if requested is not None:
            if requested.value == RequestedProcessExecutionMode.respond_async.value:
                # client wants async - do we support it?
                process_supports_async = (
                        ProcessExecutionMode.async_execute.value in
                        processor.process_description.job_control_options
                )
                if self.is_async and process_supports_async:
                    chosen_mode = ProcessExecutionMode.async_execute
                    additional_headers = {
                        'Preference-Applied': (
                            RequestedProcessExecutionMode.respond_async.value)
                    }
                else:
                    chosen_mode = ProcessExecutionMode.sync_execute
                    additional_headers = {
                        'Preference-Applied': (
                            RequestedProcessExecutionMode.wait.value)
                    }
            else:
                # client wants sync - pygeoapi implicitly supports sync mode
                logger.debug('Synchronous execution')
                chosen_mode = ProcessExecutionMode.sync_execute
                additional_headers = {
                    'Preference-Applied': RequestedProcessExecutionMode.wait.value}
        else:  # client has no preference
            # according to OAPI - Processes spec we ought to respond with sync
            logger.debug('Synchronous execution')
            chosen_mode = ProcessExecutionMode.sync_execute
            additional_headers = {}

        has_deployment = getattr(processor, "deployment_info", None) is not None
        if chosen_mode == ProcessExecutionMode.async_execute and not has_deployment:
            logger.warning(
                "Cannot run asynchronously on non-deployed processes - "
                "Switching to sync"
            )
            chosen_mode = ProcessExecutionMode.sync_execute
            additional_headers[
                "Preference-Applied"
            ] = RequestedProcessExecutionMode.wait.value
        return chosen_mode, additional_headers

    def _execute_prefect_processor(
            self,
            job_id: str,
            processor: BasePrefectProcessor,
            chosen_mode: ProcessExecutionMode,
            execution_request: ExecuteRequest,
    ) -> tuple[str, Any, JobStatus]:
        """Execute custom prefect processor.

        Execution is triggered by one of three ways:

        - if there is a deployment for the process, then run wherever the
          deployment is housed. Depending on the chosen execution mode, runs
          either:
            - asynchronously
            - synchronously
        - If there is no deployment for the process, then run locally and
          synchronously
        """
        run_params = {
            "job_id": job_id,
            "execution_request": execution_request.model_dump(
                by_alias=True, exclude_none=True
            ),
        }
        flow_run_name = self._job_id_to_flow_run_name(job_id)
        flow_result = {}
        if processor.deployment_info is None:  # will run locally and sync
            flow_fn = processor.__class__.process_flow.with_options(
                flow_run_name=flow_run_name, persist_result=True,
                result_serializer=self.result_serializer)
            # Preserve the manager's existing local storage contract without
            # registering a new server block. Mutate only this invocation's copy.
            flow_fn.result_storage = self.result_storage
            if chosen_mode == ProcessExecutionMode.sync_execute:
                logger.info("synchronous execution without deployment")
                try:
                    flow_result = flow_fn(**run_params)
                except Exception:
                    raise ProcessorExecuteError('Process execution failed') from None
            else:
                raise NotImplementedError("Cannot run regular processes async")
        else:
            # if there is a deployment, then we must rely on the flow function
            # having been explicitly configured to:
            # - persist results
            # - log prints
            #
            # deployed flows cannot be modified in the same way as local ones
            deployment_name = (
                f"{processor.process_description.id}/{processor.deployment_info.name}"
            )
            run_kwargs = {
                "name": deployment_name,
                "parameters": run_params,
                "flow_run_name": flow_run_name,
            }
            if chosen_mode == ProcessExecutionMode.sync_execute:
                logger.info("synchronous execution with deployment")
                deployed = run_deployment(**run_kwargs)
                if deployed.state is None:
                    raise ProcessorExecuteError('Deployment has no completed state')
                flow_result = deployed.state.result()
            else:
                logger.info("asynchronous execution")
                run_deployment(
                    **run_kwargs, timeout=0  # has the effect of returning immediately
                )
                return 'application/json', None, JobStatus.accepted
        generated_outputs, mime_types = self._load_flow_outputs(flow_result, job_id)
        # multiple outputs via multipart/related are not supported yet
        if mime_types:
            return mime_types[0], _external_output(mime_types[0], generated_outputs[0]), JobStatus.successful
        else:
            return "text/plain", "success", JobStatus.successful

    def _execute_base_processor(
            self,
            job_id: str,
            processor: BaseProcessor,
            execution_request: ExecuteRequest,
            # ) -> JobStatusInfoInternal:
    ) -> tuple[str, Any, JobStatus]:
        """Execute a regular pygeoapi process via prefect.

        This wraps the pygeoapi processor.execute() call in a prefect flow,
        which is then run locally.

        After the process is executed, this method mimics the default pygeoapi
        manager's behavior of saving generated outputs to disk.
        """
        execution_parameters = execution_request.model_dump(
            by_alias=True, exclude_none=True)
        input_parameters = execution_parameters.get("inputs", {})

        @flow(
            name=processor.metadata["id"],
            version=processor.metadata["version"],
            flow_run_name=self._job_id_to_flow_run_name(job_id),
            persist_result=True,
            log_prints=True,
            validate_parameters=True,
            task_runner=ConcurrentTaskRunner(),  # this should be configurable
            retries=0,  # this should be configurable
            retry_delay_seconds=0,  # this should be configurable
            timeout_seconds=None,  # this should be configurable
        )
        def executor(data_: dict):
            """Run a vanilla pygeoapi process as a prefect flow.
            """
            try:
                output_media_type, generated_output = processor.execute(data_)
            except RuntimeError as err:
                raise ProcessorExecuteError(str(err)) from err
            else:
                # now try to save outputs to local disk, similarly to what the
                # `pygeoapi.BaseManager._execute_handler_sync()` method does
                filename = f"{processor.metadata['id']}-{job_id}"
                logger.debug(f'writing output to {self.output_dir.basepath}/{filename}')
                if isinstance(generated_output, dict):
                    contents = json.dumps(generated_output, sort_keys=True, indent=4).encode('utf-8')
                else:
                    contents = generated_output
                self.output_dir.write_path(filename, contents)
                return {
                    'results': [
                        {
                            'mime_type': output_media_type,
                            'location': f'{self.output_dir.basepath}/{filename}',
                            'filename': filename
                        }
                    ]
                }

        executor.result_storage = self.result_storage
        executor.result_serializer = self.result_serializer
        flow_result = executor(input_parameters)
        generated_output = self.output_dir.read_path(flow_result['results'][0]['filename'])
        return flow_result['results'][0]['mime_type'], generated_output, JobStatus.successful

    def execute_process(
            self,
            process_id: str,
            data_dict: dict,
            execution_mode: Optional[RequestedProcessExecutionMode] = None,
            requested_outputs: Optional[dict] = None,
            subscriber: Optional[Subscriber] = None,
            requested_response: Optional[RequestedResponse] = RequestedResponse.raw.value
    ) -> tuple[str, str, Any, JobStatus, Optional[dict[str, str]]]:
        """pygeoapi compatibility method.

        Contrary to pygeoapi, which stores requested execution parameters as
        a plain dictionary, pygeoapi-prefect rather uses a
        `schemas.ExecuteRequest` instance instead - this allows parsing the
        input data with the pydantic models crafted from the OGC API -
        Processes schemas. Thus, this method performs a light validation of the
        input data, converts it from a dict to a proper ExecuteRequest and
        forwards it to the `_execute` method, where execution is handled.
        Finally, it receives whatever results are generated and converts
        back to the data structure expected by pygeoapi.

        Also, note that current versions of pygeoapi only pass the `inputs`
        property of the execute request to the process manager. Therefore it
        is not possible to respond to additional execution request parameters,
        even if pygeoapi-prefect does support them.

        This means that, for the moment, pygeoapi does not pass other keys in
        the OAPIP `execute.yaml` schema, which are:

        - outputs
        - response
        - subscriber

        for more on this see:

        https://github.com/geopython/pygeoapi/issues/1285

        """
        # ToDo: properly implement the additional arguments
        #  requested_outputs, subscriber and requested_response
        # execution_request = ExecuteRequest(**data_dict)
        # this can raise a pydantic validation error
        execution_request = ExecuteRequest(inputs=data_dict)

        # Add ownership information to the request
        try:
            execution_request.properties["user_id"] = g.get("user_id")
        except AttributeError as err:
            raise ProcessorExecuteError('Execution identity unavailable') from None

        policy = getattr(self, 'access_policy', None)
        if policy is not None:
            policy.bind(process_id, execution_request)

        execution_result = self._execute(
            process_id=process_id,
            execution_request=execution_request,
            requested_execution_mode=execution_mode,
        )
        (
            job_id,
            output_media_type,
            generated_output,
            status,
            additional_headers
        ) = execution_result
        return (
            job_id,
            output_media_type,
            generated_output,
            status,
            additional_headers,
        )

    def _schedule_prefect_processor(
            self,
            schedule_id: str,
            processor: BasePrefectProcessor,
            execution_request: ExecuteRequest,
    ) -> tuple[str, JobStatus]:
        run_params = {
            "job_id": "",
            "execution_request": execution_request.model_dump(
                by_alias=True, exclude_none=True
            )
        }
        execution_request.properties['schedule_id'] = schedule_id
        run_params['execution_request'] = execution_request.model_dump(by_alias=True, exclude_none=True)
        if execution_request.inputs['execution_interval'] is None:
            raise AttributeError("Input 'execution_interval' not found.")
        cron_schedule = execution_request.inputs['execution_interval'].value['cron']
        deploy_name = self._schedule_id_to_deploy_name(schedule_id)

        flow_fn = processor.process_flow.with_options(
            persist_result=True, result_serializer=self.result_serializer)
        flow_fn.result_storage = self.result_storage

        source_name = os.path.dirname((inspect.getfile(processor.__class__)))
        module_name = os.path.basename(inspect.getfile(processor.__class__))
        entrypoint = str.join(":", [module_name, "process_flow"])

        try:
            deploy_id = flow_fn.from_source(
                source=source_name,
                entrypoint=entrypoint,
            ).deploy(name=deploy_name, cron=cron_schedule, work_pool_name="kommonitor-work-pool",
                     parameters=run_params, build=False, push=False)
            logger.debug(f'Successfully created deployment {deploy_id}')
        except httpx.ConnectError as err:
            logger.error(f"Could not connect to prefect server to create deployment: {str(err)}")
            return "text/plain", JobStatus.failed

        return "text/plain", JobStatus.successful

    def _schedule(
            self,
            process_id: str,
            execution_request: ExecuteRequest,
    ) -> tuple[str, str, JobStatus]:
        """Process scheduling handler.

        This manager is able to execute two types of processes:
        """
        processor = self.get_processor(process_id)

        policy = getattr(self, 'access_policy', None)
        if policy is not None and hasattr(policy, 'bind_processor'):
            policy.bind_processor(processor, execution_request)

        schedule_id = str(uuid.uuid4())
        if isinstance(processor, BasePrefectProcessor):
            output_media_type, current_job_status = self._schedule_prefect_processor(
                schedule_id, processor, execution_request
            )
        else:
            raise NotImplementedError
        return (
            schedule_id,
            output_media_type,
            current_job_status
        )

    def schedule_process(
            self,
            process_id: str,
            data_dict: dict
    ) -> tuple[str, str, JobStatus]:
        execution_request = ExecuteRequest(inputs=data_dict)

        # Add ownership information to the request
        try:
            execution_request.properties["user_id"] = g.get("user_id")
        except AttributeError as err:
            raise ProcessorExecuteError('Execution identity unavailable') from None

        policy = getattr(self, 'access_policy', None)
        if policy is not None:
            policy.bind(process_id, execution_request, schedule=True)

        execution_result = self._schedule(
            process_id=process_id,
            execution_request=execution_request,
        )
        (
            schedule_id,
            output_media_type,
            status
        ) = execution_result
        return (
            schedule_id,
            output_media_type,
            status,
        )

    def _execute(
            self,
            process_id: str,
            execution_request: ExecuteRequest,
            requested_execution_mode: RequestedProcessExecutionMode | None = None,
    ) -> tuple[str, str, Any, JobStatus, dict[str, str]]:
        """Process execution handler.

        This manager is able to execute two types of processes:

        - Normal pygeoapi processes, i.e. those that derive from
          `pygeoapi.process.base.BaseProcessor`. These are made into prefect flows
          and are run with prefect. These always run locally.

        - Custom prefect-aware processes, which derive from
          `pygeoapi_prefect.processes.base.BasePrefectProcessor`. These are able to take
          full advantage of prefect's features, which includes running elsewhere, as
          defined by deployments.
        """
        processor = self.get_processor(process_id)
        policy = getattr(self, 'access_policy', None)
        if policy is not None and hasattr(policy, 'bind_processor'):
            policy.bind_processor(processor, execution_request)
        chosen_mode, additional_headers = self._select_execution_mode(
            requested_execution_mode, processor
        )
        job_id = str(uuid.uuid4())
        if isinstance(processor, BasePrefectProcessor):
            output_media_type, generated_output, current_job_status = self._execute_prefect_processor(
                job_id, processor, chosen_mode, execution_request
            )
        else:
            output_media_type, generated_output, current_job_status = (
                self._execute_base_processor(job_id, processor, execution_request)
            )
        # return job_status, additional_headers
        return (
            job_id,
            output_media_type,
            generated_output,
            current_job_status,
            additional_headers
        )

    def get_job_result(self, job_id: str) -> Tuple[str, Any]:
        try:
            job = self.get_job_internal(job_id, include_output=True)
            # multiple outputs via multipart/related are not supported yet
            generated_outputs, mime_types = self._load_flow_outputs(job.generated_outputs, job_id)
            if not generated_outputs:
                raise JobResultNotFoundError()
            return mime_types[0], _external_output(mime_types[0], generated_outputs[0])
        except JobNotFoundError as err:
            raise JobResultNotFoundError()

    def get_job_result_resource(self, job_id: str, resource: str):
        job = self.get_job_internal(job_id, include_output=True)
        if not isinstance(job.generated_outputs, dict):
            raise JobResultNotFoundError()
        results = job.generated_outputs.get('results', [])
        selected = [item for item in results if item.get('filename') == resource]
        if len(selected) != 1:
            raise JobResultNotFoundError()
        descriptor = dict(job.generated_outputs, results=selected)
        outputs, media_types = self._load_flow_outputs(descriptor, job_id)
        if not outputs:
            raise JobResultNotFoundError()
        return media_types[0], outputs[0]

    def get_authorized_file(self, job_id: str, filename: str):
        self.get_job_internal(job_id)
        policy = getattr(self, 'access_policy', None)
        if policy is None:
            raise JobNotFoundError()
        return policy.file(job_id, filename)

    def _flow_run_to_job_status(
            self, flow_run: FlowRun, prefect_flow: Flow, include_output=True
    ) -> JobStatusInfoInternal:
        job_id = _flow_run_job_id(flow_run)
        self._authorize(flow_run, job_id)
        flow_result = None
        if include_output and flow_run.state_type == StateType.COMPLETED:
            try:
                flow_result = flow_run.state.result(raise_on_failure=False)
            except (MissingResult, UnfinishedRun, ValueError) as err:
                logger.warning(f"Could not get flow_run results: {err}")
        execution_request = ExecuteRequest.model_construct(**flow_run.parameters["execution_request"])
        return JobStatusInfoInternal(
            jobID=job_id,
            execution_properties=execution_request.properties,
            status=self.prefect_state_map[flow_run.state_type],
            message=None,
            processID=prefect_flow.name,
            created=flow_run.created,
            started=flow_run.start_time,
            finished=flow_run.end_time,
            requested_response_type=execution_request.response,
            requested_outputs=execution_request.outputs,
            generated_outputs=flow_result,
        )

    def _deployment_to_schedule_status(
            self, deployment: DeploymentResponse, prefect_flow: Flow, flow_runs: list[FlowRun],
    ) -> ScheduleStatusInfoInternal:
        schedule_id = self._deploy_name_to_schedule_id(deployment.name)
        job_ids = [_flow_run_job_id(f) for f in flow_runs
                   if self._visible(f, _flow_run_job_id(f))]
        try:
            schedule_inputs = deployment.parameters['execution_request']['inputs']
            user_id = deployment.parameters['execution_request']['properties']['user_id']
        except KeyError:
            schedule_inputs = ''
            user_id = ''
        return ScheduleStatusInfoInternal(
            process_id=prefect_flow.name,
            schedule_id=schedule_id,
            job_ids=job_ids,
            user_id=user_id,
            created=deployment.created,
            updated=deployment.updated,
            status=deployment.status,
            active=deployment.schedules[0].active if deployment.schedules else False,
            cron=deployment.schedules[0].schedule.cron if deployment.schedules else None,
            inputs=schedule_inputs
        )

    def _load_flow_outputs(self, flow_result: dict, job_id: str | None = None) -> tuple[list, list] | tuple[None, None]:
        if not isinstance(flow_result, dict):
            raise JobResultNotFoundError()
        generated_outputs = []
        mime_types = []
        results = flow_result.get('results', [])
        for result in results:
            provider = result['provider']
            storage_type = flow_result['providers'][provider]['type']
            basepath = flow_result['providers'][provider]['basepath']
            policy = getattr(self, 'access_policy', None)
            if policy is not None:
                from pathlib import Path
                if storage_type.lower() != 'localfilesystem' or Path(basepath).is_symlink() or Path(basepath).resolve() != policy.result_directory(job_id):
                    raise JobResultNotFoundError()
                path, mime = policy.file(job_id, result['filename'])
                generated_outputs.append(path.read_bytes())
                mime_types.append(mime)
                continue
            output_dir = get_storage(storage_type, basepath=basepath)
            try:
                generated_outputs.append(output_dir.read_path(result['filename']))
                mime_types.append(result['mime_type'])
            except Exception as ex:
                logger.error(f"Error while trying to read result file {result['filename']} from {basepath}")
                logger.debug(ex)
        if len(generated_outputs) > 0:
            return (generated_outputs, mime_types)
        else:
            return (None, None)

def delete_flow_outputs(flow_result: dict, *, job_id: str | None = None) -> bool:
    # No arbitrary provider dispatch during maintenance. The caller binds the job.
    if not isinstance(flow_result, dict) or not job_id:
        return False
    results = flow_result.get('results', [])
    success = True
    for result in results:
        provider = result['provider']
        storage_type = flow_result['providers'][provider]['type']
        basepath = flow_result['providers'][provider]['basepath']
        root = Path(os.getenv('PROCESS_RESULTS_DIR', '/tmp')).resolve()
        directory = Path(basepath)
        if storage_type.lower() != 'localfilesystem' or directory.is_symlink() or directory.resolve() != root / (FLOW_RUN_NAME_PREFIX + job_id):
            return False
        try:
            job_result_dir = directory
            if os.path.exists(job_result_dir):
                shutil.rmtree(job_result_dir)
                logger.info(f"Successfully deleted job results from {basepath}")
            else :
                logger.warning(f"Job results does not exist. Nothing to delete from {basepath}.")
                return False

        except Exception as ex:
            logger.error(f"Error while trying to delete job results from {basepath}")
            logger.error(ex)
            success = False
    return success


def get_flow_runs(
        status: list[JobStatus] | None = None
) -> list[JobStatusInfoInternal]:
    """Get a list of flow runs, optionally filtered by status.

    """
    if status is not None:
        prefect_states = []
        for s in status:
            for k, v in STATE_MAP.items():
                if s == v:
                    prefect_states.append(k)
    else:
        prefect_states = [
            StateType.RUNNING,
            StateType.COMPLETED,
            StateType.CRASHED,
            StateType.CANCELLED,
            StateType.CANCELLING,
            StateType.FAILED
        ]
    try:
        flow_runs = _get_prefect_flow_runs(prefect_states, FLOW_RUN_NAME_PREFIX)
    except httpx.ConnectError as err:
        logger.error(f"Could not connect to prefect server: {str(err)}")
        flow_runs = []

    return flow_runs


async def _read_all(reader, **filters):
    """Do not mistake Prefect's default first page for the authorized total."""
    records = []
    for offset in range(0, 100000, 100):
        page = await reader(limit=100, offset=offset, **filters)
        records.extend(page)
        if len(page) < 100:
            return records
    # Return no partial count after the bounded server-enumeration ceiling.
    raise JobError('Process enumeration capacity exceeded')


async def _get_prefect_flow_runs(
        states: list[StateType] | None = None, name_like: str | None = None
) -> list[FlowRun]:
    """Retrieve existing prefect flow_runs, optionally filtered by state and name"""
    if states is not None:
        state_filter = filters.FlowRunFilterState(
            type=filters.FlowRunFilterStateType(any_=states)
        )
    else:
        state_filter = None
    if name_like is not None:
        name_like_filter = filters.FlowRunFilterName(like_=name_like)
    else:
        name_like_filter = None
    async with get_client() as client:
        response = await _read_all(client.read_flow_runs,
            flow_run_filter=filters.FlowRunFilter(
                state=state_filter,
                name=name_like_filter,
            ),
            sort=sorting.FlowRunSort.START_TIME_DESC
        )
        if name_like == FLOW_RUN_NAME_PREFIX:
            scheduled = await _read_all(client.read_flow_runs,
                deployment_filter=filters.DeploymentFilter(
                    name=filters.DeploymentFilterName(like_=DEPLOY_NAME_PREFIX)),
                flow_run_filter=filters.FlowRunFilter(state=state_filter),
                sort=sorting.FlowRunSort.START_TIME_DESC)
            response = list({str(run.id): run for run in response + scheduled}.values())
    return response


async def _get_prefect_flow_run(flow_run_name: str) -> tuple[FlowRun, Flow] | None:
    """Retrieve prefect flow_run details."""
    async with get_client() as client:
        flow_runs = await client.read_flow_runs(
            flow_run_filter=filters.FlowRunFilter(
                name=filters.FlowRunFilterName(any_=[flow_run_name])
            ),
            sort=sorting.FlowRunSort.START_TIME_DESC
        )
        try:
            flow_run = flow_runs[0]
        except IndexError:
            try:
                job_id = flow_run_name.removeprefix(FLOW_RUN_NAME_PREFIX)
                flow_run = await client.read_flow_run(uuid.UUID(job_id))
                if _flow_run_job_id(flow_run) != job_id or not flow_run.parameters.get('execution_request'):
                    return None
                prefect_flow = await client.read_flow(flow_run.flow_id)
                result = flow_run, prefect_flow
            except (ObjectNotFound, ValueError):
                result = None
        else:
            prefect_flow = await client.read_flow(flow_run.flow_id)
            result = flow_run, prefect_flow
        return result


async def _get_prefect_flow_runs_for_deployment(deployment_name: str) -> list[FlowRun] | None:
    """Retrieve prefect flow_run details."""
    async with get_client() as client:
        flow_runs = await _read_all(client.read_flow_runs,
            deployment_filter=filters.DeploymentFilter(
                name=filters.DeploymentFilterName(any_=[deployment_name])
            ),
            sort=sorting.FlowRunSort.START_TIME_DESC
        )
        return flow_runs



async def _get_prefect_flow(flow_id: uuid.UUID) -> Flow:
    """Retrive prefect flow details."""
    async with get_client() as client:
        return await client.read_flow(flow_id)


async def _get_prefect_deployments(
        name_like: str | None = None
) -> list[DeploymentResponse]:
    """Retrieve existing prefect deployments, optionally filtered by name"""
    if name_like is not None:
        name_like_filter = filters.DeploymentFilterName(like_=name_like)
    else:
        name_like_filter = None
    async with get_client() as client:
        response = await _read_all(client.read_deployments,
            deployment_filter=filters.DeploymentFilter(
                name=name_like_filter,
            )
        )
    return response


async def _get_prefect_deployment(deployment_name: str) -> tuple[DeploymentResponse, Flow, list[FlowRun]] | None:
    """Retrieve prefect deployment details."""
    async with get_client() as client:
        deployments = await client.read_deployments(
            deployment_filter=filters.DeploymentFilter(
                name=filters.DeploymentFilterName(any_=[deployment_name])
            )
        )
        try:
            deployment = deployments[0]
        except IndexError:
            result = None
        else:
            prefect_flow = await client.read_flow(deployment.flow_id)
            flow_runs = await _read_all(client.read_flow_runs,
                deployment_filter=filters.DeploymentFilter(
                    name=filters.DeploymentFilterName(any_=[deployment_name])
                ),
                sort=sorting.FlowRunSort.START_TIME_DESC
            )
            result = deployment, prefect_flow, flow_runs
        return result


async def _delete_prefect_deployment(deployment_name: str) -> DeploymentResponse | None:
    """Delete prefect deployment details."""
    async with get_client() as client:
        deployments = await client.read_deployments(
            deployment_filter=filters.DeploymentFilter(
                name=filters.DeploymentFilterName(any_=[deployment_name])
            )
        )
        try:
            deployment = deployments[0]
        except IndexError:
            result = None
        else:
            await client.delete_deployment(deployment.id)
            result = deployment
        return result


async def _delete_prefect_flow_run(flow_run_name: str) -> DeploymentResponse | None:
    """Delete prefect flow_run."""
    async with get_client() as client:
        flow_runs = await client.read_flow_runs(
            flow_run_filter=filters.FlowRunFilter(
                name=filters.FlowRunFilterName(any_=[flow_run_name])
            ),
            sort=sorting.FlowRunSort.START_TIME_DESC
        )
        try:
            flow_run = flow_runs[0]
        except IndexError:
            try:
                job_id = flow_run_name.removeprefix(FLOW_RUN_NAME_PREFIX)
                flow_run = await client.read_flow_run(uuid.UUID(job_id))
                if _flow_run_job_id(flow_run) != job_id:
                    return None
                await client.delete_flow_run(flow_run.id)
                result = flow_run
            except (ObjectNotFound, ValueError):
                result = None
        else:
            await client.delete_flow_run(flow_run.id)
            result = flow_run
        return result

    
async def _trigger_prefect_flow_run_for_deployment(deployment_name: str) -> DeploymentResponse | None:
    """Trigger prefect deployment flow run."""
    async with get_client() as client:
        deployments = await client.read_deployments(
            deployment_filter=filters.DeploymentFilter(
                name=filters.DeploymentFilterName(any_=[deployment_name])
            )
        )
        try:
            deployment = deployments[0]
        except IndexError:
            result = None
        else:
            job_id = str(uuid.uuid4())
            flow_run = await client.create_flow_run_from_deployment(
                deployment.id, parameters={'job_id': job_id}, name=FLOW_RUN_NAME_PREFIX + job_id)
            result = flow_run
        return result
