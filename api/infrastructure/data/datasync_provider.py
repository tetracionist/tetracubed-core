"""Pulumi Dynamic Provider for DataSync task execution"""
import pulumi
from pulumi.dynamic import ResourceProvider, CreateResult, DiffResult, UpdateResult, Resource
import boto3
from botocore.waiter import WaiterModel, create_waiter_with_client
from loguru import logger
from typing import Optional

from infrastructure.ecs.ecs_service_provider import stop_service


def create_waiter_config():
    """Creates custom waiter config for DataSync task completion"""
    return {
        "version": 2,
        "waiters": {
            "TaskExecutionComplete": {
                "delay": 30,
                "maxAttempts": 60,  # approx. 30 min timeout
                "operation": "DescribeTaskExecution",
                "acceptors": [
                    {
                        "matcher": "path",
                        "argument": "Status",
                        "expected": "SUCCESS",
                        "state": "success",
                    },
                    {
                        "matcher": "path",
                        "argument": "Status",
                        "expected": "ERROR",
                        "state": "failure",
                    },
                    {
                        "matcher": "path",
                        "argument": "Status",
                        "expected": "CANCELED",
                        "state": "failure",
                    },
                ],
            }
        },
    }


# What delete() needs to know, so it has to survive in the stack's state.
RECORDED = ("task_arn", "task_name", "run_on_delete", "cluster_name", "service_name")


class DataSyncExecutionProvider(ResourceProvider):
    """
    Dynamic provider that executes DataSync tasks during Pulumi operations.
    Inherits AWS credentials from Pulumi's AWS provider (including OIDC).

    - create(): Runs during 'pulumi up' (e.g., S3 -> EFS to load data)
    - delete(): Runs during 'pulumi destroy' (e.g., EFS -> S3 to save data)
    """

    def _execute_task(self, task_arn: str, task_name: str, operation: str) -> str:
        """Common logic to execute and wait for DataSync task"""
        try:
            # boto3 reads AWS credentials and region from the standard
            # credential chain (env vars / instance metadata). AWS_REGION
            # must be set on the Pulumi process — provided by the ESC
            # environment's `environmentVariables` block.
            datasync_client = boto3.client('datasync')

            logger.info(f"[{operation}] Starting DataSync task: {task_name}")

            # Start task execution
            response = datasync_client.start_task_execution(TaskArn=task_arn)
            task_execution_arn = response["TaskExecutionArn"]

            logger.info(f"[{operation}] Task started: {task_execution_arn}")

            # Wait for completion using custom waiter
            waiter_config = create_waiter_config()
            model = WaiterModel(waiter_config)
            waiter = create_waiter_with_client(
                "TaskExecutionComplete", model, datasync_client
            )

            logger.info(f"[{operation}] Waiting for completion (max 30 minutes)...")
            waiter.wait(TaskExecutionArn=task_execution_arn)

            logger.info(f"[{operation}] ✓ Task completed successfully: {task_execution_arn}")

            return task_execution_arn

        except Exception as e:
            logger.exception(f"[{operation}] DataSync task failed: {e}")
            raise Exception(f"DataSync {operation} failed for {task_name}: {str(e)}")

    def create(self, props: dict) -> CreateResult:
        """
        Executes DataSync task during 'pulumi up'.
        Use this for S3 -> EFS (load data after infrastructure is created).
        """
        task_arn = props["task_arn"]
        task_name = props.get("task_name", "datasync-task")
        run_on_create = props.get("run_on_create", True)
        run_on_delete = props.get("run_on_delete", False)
        # Stored for delete
        service = {k: props.get(k) for k in ("cluster_name", "service_name")}

        if not run_on_create:
            logger.info(f"Skipping execution on create for: {task_name}")
            return CreateResult(
                id_=f"{task_name}-skipped",
                outs={
                    "task_arn": task_arn,
                    "task_name": task_name,
                    "run_on_delete": run_on_delete,  # Store for delete
                    "status": "SKIPPED",
                    **service,
                }
            )

        task_execution_arn = self._execute_task(task_arn, task_name, "CREATE")

        return CreateResult(
            id_=task_execution_arn,
            outs={
                "task_execution_arn": task_execution_arn,
                "task_arn": task_arn,
                "task_name": task_name,
                "run_on_delete": run_on_delete,  # Store for delete
                "status": "SUCCESS",
                **service,
            }
        )

    def diff(self, id_: str, olds: dict, news: dict) -> DiffResult:
        return DiffResult(changes=any(olds.get(k) != news.get(k) for k in RECORDED))

    def update(self, id_: str, olds: dict, news: dict) -> UpdateResult:
        """Copies nothing. Without this, Pulumi's default update erases what we
        recorded, and the next stop would skip the save and delete the world."""
        return UpdateResult(outs={**olds, **{k: news.get(k) for k in RECORDED}})

    def delete(self, id_: str, props: dict) -> None:
        """
        Executes DataSync task during 'pulumi destroy'.
        Use this for EFS -> S3 (save data before infrastructure is destroyed).
        """
        # During delete, props might only contain outputs, not inputs
        # Check for both input and output property names
        task_arn = props.get("task_arn") or props.get("task_execution_arn")
        task_name = props.get("task_name", "datasync-task")
        run_on_delete = props.get("run_on_delete", False)

        if "run_on_delete" not in props and id_.endswith("-skipped"):
            # Only the save step skips its run on create, so this is one whose record is lost.
            raise Exception("The save step has no record of what to save; refusing to delete the world")

        if not run_on_delete:
            logger.info(f"Skipping execution on delete for: {task_name}")
            return

        if not task_arn:
            # Carrying on would destroy the EFS copy without having saved it.
            raise Exception(f"No task ARN recorded for {task_name}; refusing to skip the save")

        # Never save a world that is still being written to. Normally the server
        # is already stopped here, but an interrupted start can leave one running.
        if props.get("service_name"):
            stop_service(props["cluster_name"], props["service_name"])

        self._execute_task(task_arn, task_name, "DELETE")


class DataSyncExecution(Resource):
    """
    Pulumi custom resource for DataSync task execution.

    Args:
        task_arn: The ARN of the DataSync task to execute
        task_name: Friendly name for logging
        run_on_create: Execute task during 'pulumi up' (default: True)
        run_on_delete: Execute task during 'pulumi destroy' (default: False)
        cluster_name, service_name: Service to stop before a run_on_delete save
    """

    task_execution_arn: pulumi.Output[str]
    status: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        task_arn: pulumi.Input[str],
        task_name: Optional[str] = None,
        run_on_create: bool = True,
        run_on_delete: bool = False,
        cluster_name: Optional[pulumi.Input[str]] = None,
        service_name: Optional[pulumi.Input[str]] = None,
        opts: Optional[pulumi.ResourceOptions] = None
    ):
        super().__init__(
            DataSyncExecutionProvider(),
            name,
            {
                "task_arn": task_arn,
                "task_name": task_name or name,
                "run_on_create": run_on_create,
                "run_on_delete": run_on_delete,
                "cluster_name": cluster_name,
                "service_name": service_name,
                "task_execution_arn": None,  # Will be populated by provider
                "status": None,
            },
            opts
        )
