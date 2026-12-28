import json

import pulumi
import pulumi_aws as aws
from pulumi import ComponentResource, ResourceOptions


def _assume_role_policy(condition: dict | None = None) -> str:
    statement = {
        "Effect": "Allow",
        "Principal": {"Service": "ecs-tasks.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }
    if condition:
        statement["Condition"] = condition
    return json.dumps({"Version": "2012-10-17", "Statement": [statement]})


class EcsBaseComponent(ComponentResource):
    """Cluster and IAM roles shared by every world."""

    def __init__(self, name: str, config, opts: ResourceOptions = None):
        super().__init__("custom:compute:ECSBase", name, None, opts)
        child = ResourceOptions(parent=self)

        account = aws.get_caller_identity().account_id
        region = aws.get_region().region

        self.cluster = aws.ecs.Cluster(config.ecs_cluster_name, opts=child)

        self.execution_role = aws.iam.Role(
            "ecsTaskExecutionRole", assume_role_policy=_assume_role_policy(), opts=child
        )
        self.execution_policy = aws.iam.RolePolicyAttachment(
            "ecsTaskExecutionRolePolicy",
            role=self.execution_role.name,
            policy_arn="arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy",
            opts=child,
        )
        self.task_role = aws.iam.Role(
            "ecsTaskRole",
            assume_role_policy=_assume_role_policy({
                "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{region}:{account}:*"},
                "StringEquals": {"aws:SourceAccount": account},
            }),
            opts=child,
        )


class EcsComponent(ComponentResource):
    """One world's Minecraft service. EcsServiceManager scales it, not Pulumi."""

    def __init__(self, name: str, config, base: dict, efs, extra_env: dict, mods: list[str],
                 opts: ResourceOptions = None):
        super().__init__("custom:compute:ECS", name, None, opts)

        environment = {
            "EULA": "TRUE",
            "TYPE": "FABRIC",
            "VERSION": config.minecraft_version or "LATEST",
            "MOTD": config.motd,
            "MAX_PLAYERS": config.max_players,
            "DIFFICULTY": config.difficulty,
            # Leave the JVM room outside the heap, or the container is OOM-killed.
            "MEMORY": f"{int(config.memory * 0.75)}M",
            # Must be shorter than stopTimeout: it bounds the final world save.
            "STOP_DURATION": 110,
            "ENABLE_AUTOPAUSE": "FALSE",
            # Lets the hub hand players over, and "tetracubed hub" send them back.
            "ACCEPTS_TRANSFERS": "TRUE",
            "RCON_CMDS_STARTUP": "\n".join(config.startup_commands),
            "MODRINTH_PROJECTS": "\n".join(config.modrinth_projects),
            "MODS": "\n".join(mods),
            **extra_env,
        }
        if config.seed:
            environment["SEED"] = config.seed  # Minecraft only reads it when it creates the world
        region = aws.get_region().region

        def container(ops):
            return json.dumps([{
                "name": "minecraft",
                "image": "itzg/minecraft-server",
                "cpu": config.cpu,
                "memory": config.memory,
                "essential": True,
                "stopTimeout": 120,  # Fargate's maximum; the default of 30s can cut off a save
                "environment": [
                    {"name": k, "value": str(v)}
                    for k, v in {**environment, "OPS": ",".join(ops)}.items()
                ],
                "portMappings": [{"containerPort": 25565, "hostPort": 25565, "protocol": "tcp"}],
                "logConfiguration": {
                    "logDriver": "awslogs",
                    "options": {
                        "awslogs-group": "/ecs/minecraft",
                        "awslogs-region": region,
                        "awslogs-stream-prefix": name,
                        "awslogs-create-group": "true",
                    },
                },
                "mountPoints": [{"containerPath": "/data", "sourceVolume": "minecraft_data"}],
            }])

        task_definition = aws.ecs.TaskDefinition(
            "minecraft-task",
            family=f"minecraft-{name}",
            container_definitions=config.ops_list.apply(container),
            runtime_platform={
                "operating_system_family": "LINUX",
                "cpu_architecture": config.cpu_architecture,
            },
            requires_compatibilities=["FARGATE"],
            network_mode="awsvpc",
            cpu=str(config.cpu),
            memory=str(config.memory),
            task_role_arn=base["task_role_arn"],
            execution_role_arn=base["execution_role_arn"],
            volumes=[{
                "name": "minecraft_data",
                "efs_volume_configuration": {"file_system_id": efs.efs.id},
            }],
            opts=ResourceOptions(
                parent=self,
                depends_on=[efs.efs_mount_target],
                replace_on_changes=["containerDefinitions"],
            ),
        )

        self.service = aws.ecs.Service(
            "minecraft-service",
            cluster=base["cluster_arn"],
            task_definition=task_definition.arn,
            desired_count=0,
            launch_type="FARGATE",
            # Never run two servers on one world, even briefly during a replacement.
            deployment_minimum_healthy_percent=0,
            deployment_maximum_percent=100,
            network_configuration={
                "subnets": [base["subnet_id"]],
                "security_groups": [base["minecraft_sg_id"]],
                "assign_public_ip": True,
            },
            opts=ResourceOptions(parent=self),
        )
