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
import subprocess
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import pulumi
from loguru import logger
from pulumi import automation as auto

from mod_link import mod_jar
from mod_server import mod_code
from worlds import DEFAULT_WORLD, World, load_worlds

PROJECT = "tetracubed"
OLD_PROJECT = "tetracubed-api"  # what it was called. Stacks still there are brought over (see bring_over)
# The ESC environment holding our settings and AWS login. It was made under the
# project's old name. Once one exists under the new name, and holds what's needed,
# it's used instead (see esc_environment), so the two never have to change together.
OLD_ESC_ENVIRONMENT = "tetracubed-api/dev"
NEW_ESC_ENVIRONMENTS = ("tetracubed/prod", "tetracubed/dev")
_esc: tuple[float, str] | None = None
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


def worlds_bucket_program():
    from config.config import Esc
    from infrastructure.storage.worlds_bucket import worlds_bucket

    # Adopting a bucket needs its name as plain text, not as a secret still to be opened.
    name = os.getenv("S3_BUCKET_NAME") or Esc().get("s3_bucket_name")
    if not name:
        raise RuntimeError("Set s3_bucket_name in ESC first")
    worlds_bucket(name)


# The hub is somewhere to stand while choosing a world, and nothing more.
HUB_ENV = {
    "TETRACUBED_HUB": "true", "LEVEL_TYPE": "minecraft:flat", "MODE": "adventure", "DIFFICULTY": "peaceful",
    "PVP": "false", "GENERATE_STRUCTURES": "false", "ALLOW_NETHER": "false", "SPAWN_PROTECTION": "0",
    "MOTD": "Tetracubed: join to choose a world",
}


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
        mod_env = {"TETRACUBED_CODE": mod_code(world), "TETRACUBED_ENABLE": "commands,ops,restore"}
        if world.shares:
            mod_env["TETRACUBED_SHARED"] = "true"
        if world.hub:
            mod_env |= HUB_ENV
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

    # Only one world may use the shared ESC hostname; otherwise a second world would
    # take over the first one's address. It's the hub's if there is one, because
    # that's where everyone joins. Otherwise it's the default world's.
    has_hub = any(other.hub for other in load_worlds().values())
    front_door = world.hub if has_hub else world.name == DEFAULT_WORLD
    hostname = world.hostname or (config.noip_hostname if front_door else None)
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

_brought_over: set[str] = set()  # stacks known not to be waiting in the old project


def bring_over(name: str) -> None:
    """Move a stack here from the project's old name, keeping everything in it.

    Every stack is reached through open_stack or existing_stack, which call this
    first. Looking for a stack only under the new project would make a running
    world seem stopped, while it stayed on with nothing able to turn it off."""
    if name in _brought_over:
        return
    try:
        old = auto.select_stack(stack_name=name, project_name=OLD_PROJECT, program=lambda: None)
    except auto.StackNotFoundError:
        _brought_over.add(name)
        return
    try:
        new = auto.select_stack(stack_name=name, project_name=PROJECT, program=lambda: None, work_dir=WORK_DIR)
    except auto.StackNotFoundError:
        new = None
    # A resource's URN names its project. Pulumi Cloud can answer the old name with
    # the stack that was moved, and then these are the new project's own resources,
    # not something left behind.
    left = [urn for urn in resource_urns(old) if f"::{OLD_PROJECT}::" in urn]
    if not left:
        _brought_over.add(name)  # nothing there, or it's the stack that already moved
        return
    if new:
        if resource_urns(new):
            raise RuntimeError(f"The stack {name} holds resources under both {OLD_PROJECT} and {PROJECT}. "
                               "Sort that out in Pulumi before changing anything")
        new.workspace.remove_stack(name)  # an empty one, made before the old was found
    full = old.workspace.pulumi_command.run(
        ["stack", "--show-name", "--fully-qualify-stack-names", "--stack", name], old.workspace.work_dir, {},
    ).stdout.strip().split("/")
    if len(full) != 3:
        raise RuntimeError(f"Couldn't work out which Pulumi organization {name} belongs to")
    logger.info(f"Moving the stack {name} from {OLD_PROJECT} to {PROJECT}")
    old.rename(f"{full[0]}/{PROJECT}/{name}")
    _brought_over.add(name)


def esc_environment() -> str:
    """Which ESC environment to use: the first new-style one that opens and holds
    both the settings and an AWS login, otherwise the old one. A half-made new one
    is never chosen, because every world would stop working. Checked every 10 minutes."""
    global _esc
    if _esc and time.monotonic() - _esc[0] < 600:
        return _esc[1]
    chosen = OLD_ESC_ENVIRONMENT
    for name in NEW_ESC_ENVIRONMENTS:
        try:
            opened = subprocess.run(["pulumi", "env", "open", name, "--format", "json"],
                                    capture_output=True, text=True, timeout=60)
            if opened.returncode:
                continue  # no such environment, which is the usual case
            values = json.loads(opened.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        settings = values.get("pulumiConfig") or {}
        has_settings = any(key.split(":")[-1] == "s3_bucket_name" for key in settings)
        if has_settings and "AWS_ACCESS_KEY_ID" in (values.get("environmentVariables") or {}):
            chosen = name
            break
        logger.warning(f"The ESC environment {name} exists but isn't complete, so {OLD_ESC_ENVIRONMENT} is still used. "
                       "It needs the settings under pulumiConfig and the AWS login under environmentVariables")
    if not _esc or _esc[1] != chosen:
        logger.info(f"Using the ESC environment {chosen}")
    _esc = (time.monotonic(), chosen)
    return chosen


def aws_keys() -> dict:
    """What boto3 needs to act as us. Pulumi gets its AWS login from ESC by itself;
    anything else has to open the environment for a short-lived one. Empty if the
    keys are already in this process's environment."""
    if os.getenv("AWS_ACCESS_KEY_ID"):
        return {}
    opened = subprocess.run(["pulumi", "env", "open", esc_environment(), "--format", "json"],
                            capture_output=True, text=True, timeout=60)
    if opened.returncode:
        raise RuntimeError(f"Couldn't open the ESC environment: {opened.stderr[-300:]}")
    env = json.loads(opened.stdout).get("environmentVariables", {})
    return {
        "aws_access_key_id": env["AWS_ACCESS_KEY_ID"],
        "aws_secret_access_key": env["AWS_SECRET_ACCESS_KEY"],
        "aws_session_token": env.get("AWS_SESSION_TOKEN"),
    }


LOG_GROUP = "/ecs/minecraft"  # every server's console output. See awslogs-group in infrastructure/ecs
LOG_DAYS = 30


def expire_logs() -> None:
    """Have AWS delete servers' console output after a month. The container makes
    the log group itself the first time one starts, with nothing ever deleted, so
    this is set after each start. It's housekeeping: failing never fails a start."""
    try:
        import boto3

        logs = boto3.client("logs", region_name=os.getenv("AWS_REGION") or "eu-west-2", **aws_keys())
        logs.put_retention_policy(logGroupName=LOG_GROUP, retentionInDays=LOG_DAYS)
    except Exception as e:
        logger.warning(f"Couldn't set server logs to expire after {LOG_DAYS} days ({type(e).__name__}). "
                       "The AWS role needs logs:PutRetentionPolicy")


def open_stack(name: str, program) -> auto.Stack:
    bring_over(name)
    stack = auto.create_or_select_stack(
        stack_name=name, project_name=PROJECT, program=program, work_dir=WORK_DIR
    )
    # Exactly one of ours attached. `env add` appends without checking, so only add it once.
    wanted, attached = esc_environment(), stack.list_environments()
    for other in attached:
        if other != wanted and other in (OLD_ESC_ENVIRONMENT, *NEW_ESC_ENVIRONMENTS):
            stack.remove_environment(other)
    if wanted not in attached:
        stack.add_environments(wanted)
    if os.getenv("AWS_REGION"):
        stack.set_config("aws:region", auto.ConfigValue(os.environ["AWS_REGION"]))
    return stack


def existing_stack(name: str) -> auto.Stack | None:
    bring_over(name)
    try:
        return auto.select_stack(
            stack_name=name, project_name=PROJECT, program=lambda: None, work_dir=WORK_DIR
        )
    except auto.StackNotFoundError:
        return None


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
    stack = existing_stack(world.stack_name)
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


def match_home(world: World) -> None:
    """A world that runs a self-hosted server's world is set up like that server,
    not like our own worlds. Otherwise it would get our Minecraft version, which
    the mod refuses (Minecraft can't undo an upgrade), and our main world's mods
    and startup game rules, which would change someone else's world.

    - Minecraft: the version the server last handed the world over under.
    - Mods: the ones that server reported which Modrinth has, at the same versions.
    - Startup commands: none.
    Anything set on the world itself still wins."""
    if not world.shares:
        return
    import mods
    import sharing  # here, because sharing needs AWS keys that most starts never touch

    if version := sharing.minecraft_version(world):
        if version != world.minecraft_version:
            logger.info(f"{world.name} will use Minecraft {version}, to match {world.shares}")
        world.minecraft_version = version
    if world.startup_commands is None:
        world.startup_commands = []
    if world.modrinth_projects is None:
        world.modrinth_projects, missing = mods.for_a_twin(world.shares)
        if missing:
            logger.warning(f"{world.name} can't install {', '.join(missing)}: Modrinth doesn't have them. "
                           f"If the world needs one, it won't open here")


def start(world: World) -> dict:
    if world.name == DEFAULT_WORLD and resource_urns(legacy := existing_stack(LEGACY_STACK)):
        if ip := outputs(legacy).get("public_ip"):
            return {"message": f"Already running on the old '{LEGACY_STACK}' stack", "public_ip": ip}
        raise RuntimeError(f"The old '{LEGACY_STACK}' stack is half-deployed. Stop the server first.")

    match_home(world)
    base = ensure_base()
    stack = open_stack(world.stack_name, lambda: world_program(world, base))

    # Already running: only repair the server and DNS (a restarted task gets a
    # new IP). A full update could replace the container under the players.
    repair = [
        urn for urn in resource_urns(stack)
        if urn.endswith(("::ecs-service-manager", "::ddns-update"))
    ]
    running = any(urn.endswith("::ecs-service-manager") for urn in repair)
    stack.up(on_output=print, **({"target": repair} if running else {}))
    expire_logs()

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
        urn for urn in resource_urns(existing_stack(world.stack_name))
        if urn.endswith(("::ddns-update", "::ecs-service-manager", "::efs-to-s3-auto"))
    ]
    if not targets:
        return {"message": f"{world.name} isn't running"}
    open_stack(world.stack_name, lambda: None).destroy(on_output=print, target=targets)
    return {"message": f"{world.name} paused successfully"}


def stop(world: World) -> dict:
    names = [world.stack_name] + ([LEGACY_STACK] if world.name == DEFAULT_WORLD else [])
    for name in names:
        if resource_urns(existing_stack(name)):
            open_stack(name, lambda: None).destroy(on_output=print)
    return {"message": f"{world.name} stopped successfully"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "pause", "stop", "base", "backups", "bucket"])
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
        elif args.action == "bucket":
            # Its own stack, and only ever run by hand: if adopting the bucket fails,
            # nothing that starts or stops a world depends on it.
            open_stack("worlds-bucket", worlds_bucket_program).up(on_output=print)
            result = {"message": "The worlds' bucket is adopted, with versions kept for 30 days"}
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
