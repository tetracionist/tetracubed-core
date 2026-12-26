"""Pulumi Dynamic Provider for ECS service lifecycle management"""
import pulumi
from pulumi.dynamic import ResourceProvider, CreateResult, DiffResult, UpdateResult, Resource
import boto3
import time
from loguru import logger
from typing import Optional


def stop_service(cluster_name: str, service_name: str, timeout: int = 600, poll: int = 5) -> None:
    """
    Scale the service to 0 and wait until every task has fully STOPPED.

    The built-in `services_stable` waiter isn't enough: it only counts RUNNING
    tasks, so it returns while Minecraft is still shutting down and saving.
    Safe to call when the service is already stopped or gone.
    """
    ecs = boto3.client("ecs")
    try:
        ecs.update_service(cluster=cluster_name, service=service_name, desiredCount=0)
    except (
        ecs.exceptions.ServiceNotActiveException,
        ecs.exceptions.ServiceNotFoundException,
        ecs.exceptions.ClusterNotFoundException,
    ) as e:
        logger.info(f"Service already gone ({type(e).__name__}); nothing to stop")
        return

    deadline = time.monotonic() + timeout
    while True:
        # A task that is shutting down is listed under desiredStatus=STOPPED.
        arns = [
            arn
            for desired in ("RUNNING", "STOPPED")
            for arn in ecs.list_tasks(
                cluster=cluster_name, serviceName=service_name, desiredStatus=desired
            )["taskArns"]
        ]
        tasks = ecs.describe_tasks(cluster=cluster_name, tasks=arns[:100])["tasks"] if arns else []
        active = [t["lastStatus"] for t in tasks if t["lastStatus"] != "STOPPED"]
        if not active:
            logger.info(f"✓ {service_name} fully stopped")
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"{service_name} still has tasks in state {active}")
        time.sleep(poll)


class EcsServiceManagerProvider(ResourceProvider):
    """Scales the ECS service up on create and down on delete."""

    def _get_public_ip(self, cluster_name: str, service_name: str) -> str:
        """Get the public IP of the running ECS task"""
        try:
            # boto3 reads AWS credentials and region from the standard
            # credential chain (env vars / instance metadata). AWS_REGION
            # must be set on the Pulumi process — provided by the ESC
            # environment's `environmentVariables` block.
            ecs_client = boto3.client('ecs')
            ec2_resource = boto3.resource('ec2')

            logger.info(f"Getting running task for service: {service_name}")

            # List running tasks
            tasks = ecs_client.list_tasks(
                cluster=cluster_name,
                serviceName=service_name,
                desiredStatus="RUNNING"
            )

            if not tasks.get("taskArns"):
                raise Exception(f"No running tasks found for service {service_name}")

            # Describe task to get ENI
            task_details = ecs_client.describe_tasks(
                cluster=cluster_name,
                tasks=tasks["taskArns"]
            )

            if not task_details.get("tasks"):
                raise Exception(f"Could not describe task for service {service_name}")

            # Extract ENI ID from task attachments
            task = task_details["tasks"][0]
            attachments = task.get("attachments", [])

            if not attachments:
                raise Exception("No network attachments found on task")

            eni_id = None
            for detail in attachments[0].get("details", []):
                if detail.get("name") == "networkInterfaceId":
                    eni_id = detail.get("value")
                    break

            if not eni_id:
                raise Exception("Could not find network interface ID in task details")

            logger.info(f"Found ENI: {eni_id}")

            # Get public IP from ENI
            eni = ec2_resource.NetworkInterface(eni_id)

            if not eni.association_attribute or 'PublicIp' not in eni.association_attribute:
                raise Exception(f"No public IP associated with ENI {eni_id}")

            public_ip = eni.association_attribute['PublicIp']
            logger.info(f"Found Public IP: {public_ip}")

            return public_ip

        except Exception as e:
            logger.exception(f"Failed to get public IP: {e}")
            raise

    def _start(self, props: dict) -> dict:
        """Scale to 1, wait until stable and return the resource outputs."""
        cluster_name, service_name = props["cluster_name"], props["service_name"]
        ecs_client = boto3.client("ecs")
        logger.info(f"Starting {service_name} (max 10 minutes)...")
        ecs_client.update_service(cluster=cluster_name, service=service_name, desiredCount=1)
        ecs_client.get_waiter("services_stable").wait(
            cluster=cluster_name,
            services=[service_name],
            WaiterConfig={"Delay": 10, "MaxAttempts": 60},
        )
        return {
            "cluster_name": cluster_name,
            "service_name": service_name,
            "public_ip": self._get_public_ip(cluster_name, service_name),
            "desired_count": 1,
            "status": "RUNNING",
        }

    def create(self, props: dict) -> CreateResult:
        try:
            outs = self._start(props)
        except Exception:
            # Pulumi won't record a failed create, so nothing would stop this
            # server later. Stop it now rather than leave it running untracked.
            logger.exception("Start failed; scaling back to 0")
            stop_service(props["cluster_name"], props["service_name"])
            raise
        return CreateResult(id_=f"{props['cluster_name']}/{props['service_name']}", outs=outs)

    def diff(self, id_: str, olds: dict, news: dict) -> DiffResult:
        """ECS gives a restarted task a new IP, so compare against the live one."""
        replaces = [k for k in ("cluster_name", "service_name") if olds.get(k) != news.get(k)]
        try:
            current = self._get_public_ip(olds["cluster_name"], olds["service_name"])
        except Exception:
            current = None  # not running: update() starts it again
        return DiffResult(
            changes=bool(replaces) or current != olds.get("public_ip"), replaces=replaces
        )

    def update(self, id_: str, olds: dict, news: dict) -> UpdateResult:
        return UpdateResult(outs=self._start(news))

    def delete(self, id_: str, props: dict) -> None:
        stop_service(props["cluster_name"], props["service_name"])


class EcsServiceManager(Resource):
    """Runs the service while this resource exists: up starts it, destroy stops it."""

    public_ip: pulumi.Output[str]
    status: pulumi.Output[str]
    desired_count: pulumi.Output[int]

    def __init__(
        self,
        name: str,
        cluster_name: pulumi.Input[str],
        service_name: pulumi.Input[str],
        opts: Optional[pulumi.ResourceOptions] = None
    ):
        super().__init__(
            EcsServiceManagerProvider(),
            name,
            {
                "cluster_name": cluster_name,
                "service_name": service_name,
                "public_ip": None,  # Will be populated by provider
                "status": None,
                "desired_count": None,
            },
            opts
        )
