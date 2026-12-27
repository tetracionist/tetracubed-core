"""Starts and stops worlds with Pulumi.

One shared "base" stack holds the network, cluster and roles. Each world is its
own stack on top. The API runs this file as a separate process per operation:

    python provision.py start|stop <world> [--result FILE]
    python provision.py base            # apply changes to the shared base
    python provision.py backups         # create the backup bucket
"""
import argparse
import fcntl
import json
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import pulumi
from loguru import logger
from pulumi import automation as auto

from mod_link import mod_jar
from mod_server import mod_code
from worlds import DEFAULT_WORLD, World, load_worlds

PROJECT = "tetracubed-api"
ESC_ENVIRONMENT = "tetracubed-api/dev"
# The single stack used before worlds had their own.
LEGACY_STACK = os.getenv("PULUMI_STACK_NAME") or "dev"
WORK_DIR = str(Path(__file__).parent)
# Pulumi runs the dynamic providers in a separate process, which has to be able
# to import infrastructure.* wherever this was launched from.
os.environ["PYTHONPATH"] = WORK_DIR
BASE_OUTPUTS = {
    "subnet_id", "subnet_arn", "minecraft_sg_id", "efs_sg_id", "efs_sg_arn",
    "cluster_name", "cluster_arn", "execution_role_arn", "task_role_arn",
    "complete",
}


# --- Pulumi programs --------------------------------------------------------

def base_program():
    from config.config import Config
    from infrastructure.ecs.ecs import EcsBaseComponent
    from infrastructure.networking.security_groups import SecurityGroupsComponent
    from infrastructure.networking.vpc import VpcComponent

    config = Config()
    vpc = VpcComponent("main", config)
    groups = SecurityGroupsComponent("main", config, vpc)
    ecs = EcsBaseComponent("main", config)

    pulumi.export("subnet_id", vpc.public_subnet.id)
    pulumi.export("subnet_arn", vpc.public_subnet.arn)
    pulumi.export("minecraft_sg_id", groups.minecraft_sg.id)
    pulumi.export("efs_sg_id", groups.efs_sg.id)
    pulumi.export("efs_sg_arn", groups.efs_sg.arn)
    pulumi.export("cluster_name", ecs.cluster.name)
    pulumi.export("cluster_arn", ecs.cluster.arn)
    pulumi.export("execution_role_arn", ecs.execution_role.arn)
    pulumi.export("task_role_arn", ecs.task_role.arn)
    # Nothing else refers to these, so without them a half-built base would look finished.
    pulumi.export("complete", pulumi.Output.all(
        vpc.route_table_association.id, ecs.execution_policy.id
    ).apply(lambda _: True))


def world_program(world: World, base: dict):
    """up: load world -> start server -> DNS. destroy runs the same in reverse:
    stop server -> save world -> delete storage. The depends_on chain is what
    guarantees that, so think through both directions before changing it."""
    from config.config import Config
    from infrastructure.data.datasync import DataSyncComponent
    from infrastructure.data.datasync_provider import DataSyncExecution
    from infrastructure.dns.ddns_provider import DynamicDnsUpdate
    from infrastructure.ecs.ecs import EcsComponent
    from infrastructure.ecs.ecs_service_provider import EcsServiceManager
    from infrastructure.storage.efs import EfsComponent

    config = Config(world)
    efs = EfsComponent(world.name, base)

    mod_env, mods = {}, list(world.mods)
    if os.getenv("PUBLIC_ADDRESS"):
        # These are opt-in for other people's servers. The worlds we host are ours to manage.
        mod_env = {"TETRACUBED_CODE": mod_code(world), "TETRACUBED_ENABLE": "commands,restore"}
        if world.shares:
            mod_env["TETRACUBED_SHARED"] = "true"
        if jar := mod_jar(config.minecraft_version):
            mods.append(jar)
            if not any(p.split(":")[0] == "fabric-api" for p in config.modrinth_projects):
                config.modrinth_projects.append("fabric-api")  # the mod can't load without it
    ecs = EcsComponent(world.name, config, base, efs, mod_env, mods)
    datasync = DataSyncComponent(world.name, config, base, efs, world.s3_prefix)

    load = DataSyncExecution(
        "s3-to-efs-auto",
        task_arn=datasync.s3_to_efs_task.arn,
        task_name="S3 to EFS (load world data)",
    )
    # Exists only once the load has succeeded, so a half-loaded world is never
    # saved back over the good copy.
    save = DataSyncExecution(
        "efs-to-s3-auto",
        task_arn=datasync.efs_to_s3_task.arn,
        task_name="EFS to S3 (save world data)",
        run_on_create=False,
        run_on_delete=True,
        cluster_name=base["cluster_name"],
        service_name=ecs.service.name,
        opts=pulumi.ResourceOptions(depends_on=[load]),
    )
    manager = EcsServiceManager(
        "ecs-service-manager",
        cluster_name=base["cluster_name"],
        service_name=ecs.service.name,
        opts=pulumi.ResourceOptions(depends_on=[load, save]),
    )

    # Only the default world may use the shared ESC hostname; otherwise a second
    # world would take over the first one's address.
    hostname = world.hostname or (config.noip_hostname if world.name == DEFAULT_WORLD else None)
    if hostname:
        DynamicDnsUpdate(
            "ddns-update",
            hostname=hostname,
            ip_address=manager.public_ip,
            username=config.noip_username,
            password=config.noip_password,
        )

    pulumi.export("public_ip", manager.public_ip)
    pulumi.export("hostname", hostname)
    pulumi.export("ecs_cluster_name", base["cluster_name"])
    pulumi.export("ecs_service_name", ecs.service.name)


# --- Stack helpers ----------------------------------------------------------

def open_stack(name: str, program) -> auto.Stack:
    stack = auto.create_or_select_stack(
        stack_name=name, project_name=PROJECT, program=program, work_dir=WORK_DIR
    )
    # `env add` appends without checking, so only add it once.
    if ESC_ENVIRONMENT not in stack.list_environments():
        stack.add_environments(ESC_ENVIRONMENT)
    if os.getenv("AWS_REGION"):
        stack.set_config("aws:region", auto.ConfigValue(os.environ["AWS_REGION"]))
    return stack


def existing_stack(name: str) -> auto.Stack | None:
    try:
        return auto.select_stack(
            stack_name=name, project_name=PROJECT, program=lambda: None, work_dir=WORK_DIR
        )
    except auto.StackNotFoundError:
        return None


_renamed: set[str] = set()  # worlds whose stack is known to be under its new name


def world_stack(world: World) -> auto.Stack | None:
    """A world's stack, if it has one. Always go through this: a stack still under
    its old name is renamed first, which keeps everything in it. Opening the new
    name without doing so would make a running world look stopped."""
    stack = existing_stack(world.stack_name)
    if world.name in _renamed:
        return stack
    old = existing_stack(world.old_stack_name)
    if old and (not stack or resource_urns(old)):
        if stack:
            if resource_urns(stack):
                raise RuntimeError(f"Both {world.old_stack_name} and {world.stack_name} hold parts of {world.name}. "
                                   "Sort that out in Pulumi before changing this world")
            stack.workspace.remove_stack(world.stack_name)  # an empty one, made before the old was found
        logger.info(f"Renaming the stack {world.old_stack_name} to {world.stack_name}")
        old.rename(world.stack_name)
        stack = existing_stack(world.stack_name)
    _renamed.add(world.name)
    return stack


def resource_urns(stack: auto.Stack | None) -> list[str]:
    """Real resources in a stack (ignoring the stack itself and its providers)."""
    if not stack:
        return []
    resources = (stack.export_stack().deployment or {}).get("resources") or []
    return [
        r["urn"] for r in resources
        if r.get("custom") and not r["type"].startswith("pulumi:")
    ]


def outputs(stack: auto.Stack | None) -> dict:
    return {k: v.value for k, v in stack.outputs().items()} if stack else {}


def world_state(stack: auto.Stack | None) -> str:
    parts = {urn.rsplit("::", 1)[-1] for urn in resource_urns(stack)}
    if "ecs-service-manager" in parts:
        return "running"
    # The world is loaded onto EFS, but nothing is running.
    return "paused" if "s3-to-efs-auto" in parts else "stopped"


def world_outputs(world: World) -> dict:
    """What the API reports. Empty when the world isn't provisioned."""
    stack = world_stack(world)
    found = outputs(stack)
    # Pausing leaves the old outputs behind, including an address AWS has taken back.
    if found and world_state(stack) == "paused":
        found.pop("public_ip", None)
        found["paused"] = True
    if not found and world.name == DEFAULT_WORLD:
        found = outputs(existing_stack(LEGACY_STACK))
    return found


# --- Operations -------------------------------------------------------------

def ensure_base(update: bool = False) -> dict:
    # Two worlds starting together must not both create the base.
    with open(Path(tempfile.gettempdir()) / f"tetracubed-base-{os.getuid()}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stack = open_stack("base", base_program)
        if update or not BASE_OUTPUTS <= outputs(stack).keys():
            logger.info("Updating the shared base")
            stack.up(on_output=print)
        return outputs(stack)


def start(world: World) -> dict:
    if world.name == DEFAULT_WORLD and resource_urns(legacy := existing_stack(LEGACY_STACK)):
        if ip := outputs(legacy).get("public_ip"):
            return {"message": f"Already running on the old '{LEGACY_STACK}' stack", "public_ip": ip}
        raise RuntimeError(f"The old '{LEGACY_STACK}' stack is half-deployed. Stop the server first.")

    base = ensure_base()
    world_stack(world)  # before opening it by name, in case it's still under its old one
    stack = open_stack(world.stack_name, lambda: world_program(world, base))

    # Already running: only repair the server and DNS (a restarted task gets a
    # new IP). A full update could replace the container under the players.
    repair = [
        urn for urn in resource_urns(stack)
        if urn.endswith(("::ecs-service-manager", "::ddns-update"))
    ]
    running = any(urn.endswith("::ecs-service-manager") for urn in repair)
    stack.up(on_output=print, **({"target": repair} if running else {}))

    result = outputs(stack)
    return {
        "message": f"{world.name} started successfully",
        "public_ip": result["public_ip"],
        "hostname": result.get("hostname"),
    }


def pause(world: World) -> dict:
    """Stop the server and save to S3, but keep EFS so the next start is quick.

    Deleting these three does exactly that (see world_program). A paused world has
    no save step left, so stopping it later only deletes the storage; starting it
    puts the save step back before the server runs."""
    if world.name == DEFAULT_WORLD and resource_urns(existing_stack(LEGACY_STACK)):
        raise RuntimeError(f"Running on the old '{LEGACY_STACK}' stack, which can't pause. Stop it instead.")
    targets = [
        urn for urn in resource_urns(world_stack(world))
        if urn.endswith(("::ddns-update", "::ecs-service-manager", "::efs-to-s3-auto"))
    ]
    if not targets:
        return {"message": f"{world.name} isn't running"}
    open_stack(world.stack_name, lambda: None).destroy(on_output=print, target=targets)
    return {"message": f"{world.name} paused successfully"}


def stop(world: World) -> dict:
    world_stack(world)  # before finding it by name, in case it's still under its old one
    names = [world.stack_name] + ([LEGACY_STACK] if world.name == DEFAULT_WORLD else [])
    for name in names:
        if resource_urns(existing_stack(name)):
            open_stack(name, lambda: None).destroy(on_output=print)
    return {"message": f"{world.name} stopped successfully"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "pause", "stop", "base", "backups"])
    parser.add_argument("world", nargs="?", default=DEFAULT_WORLD)
    parser.add_argument("--result", type=Path)
    args = parser.parse_args()

    try:
        if args.action == "base":
            ensure_base(update=True)
            result = {"message": "Base updated"}
        elif args.action == "backups":
            from infrastructure.storage.backups import backups_program

            open_stack("backups", backups_program).up(on_output=print)
            result = {"message": "Backup bucket ready"}
        else:
            world = load_worlds()[args.world]
            if world.external:
                raise RuntimeError(f"{world.name} isn't hosted on ECS")
            result = {"start": start, "pause": pause, "stop": stop}[args.action](world)
    except Exception as e:
        logger.exception(f"{args.action} {args.world} failed")
        # Pulumi puts the real error last, and Discord caps message length.
        result = {"error": str(e)[-1500:]}

    if args.result:
        args.result.write_text(json.dumps(result))
    raise SystemExit("error" in result)


if __name__ == "__main__":
    main()
