import json
import os

import pulumi


class Esc:
    """Settings from Pulumi ESC. Their names start with the project's name, which
    used to be tetracubed-api, so both spellings are read: the ESC environment
    doesn't have to be edited at the same moment as the code."""

    def __init__(self):
        self.new, self.old = pulumi.Config(), pulumi.Config("tetracubed-api")

    def get(self, key):
        value = self.new.get(key)
        return self.old.get(key) if value is None else value

    def get_secret(self, key):
        value = self.new.get_secret(key)
        return self.old.get_secret(key) if value is None else value

    def require_secret(self, key):
        value = self.get_secret(key)
        if value is None:
            raise pulumi.ConfigMissingError(self.new.full_key(key))
        return value


class Config:
    """Settings for one world: worlds.json, then env var, then Pulumi ESC."""

    def __init__(self, world=None):
        esc = Esc()

        def pick(field, env, key, default=None):
            value = getattr(world, field, None)
            if value is None:
                value = os.getenv(env) if env else None
            if value is None:
                value = esc.get(key)
            return default if value is None else value

        def pick_list(field, env, key):
            value = pick(field, env, key, [])
            return json.loads(value) if isinstance(value, str) else value

        self.s3_bucket_name = esc.require_secret("s3_bucket_name")
        self.datasync_s3_bucket_access_role = esc.require_secret("datasync_s3_bucket_access_role")

        # shared base
        self.vpc_cidr = pick("", "VPC_CIDR", "vpc_cidr", "10.0.0.0/16")
        self.ecs_cluster_name = pick("", "ECS_CLUSTER_NAME", "cluster_name", "tetracubed-cluster")

        # per world
        self.cpu = int(pick("cpu", "ECS_TASK_CPU", "cpu", 4096))
        self.memory = int(pick("memory", "ECS_TASK_MEMORY", "memory", 16384))
        self.cpu_architecture = pick("", "ECS_CPU_ARCHITECTURE", "cpu_architecture", "ARM64")
        self.minecraft_version = pick("minecraft_version", "MINECRAFT_VERSION", "minecraft_version")
        self.max_players = pick("max_players", "MINECRAFT_MAX_PLAYERS", "minecraft_max_players", 20)
        self.seed = getattr(world, "seed", None)  # per world only: ESC has none
        self.motd = pick("motd", None, "minecraft_motd", "Hello There!")
        self.difficulty = pick("difficulty", None, "difficulty", "hard")
        self.startup_commands = pick_list("startup_commands", "RCON_STARTUP_COMMANDS", "startup_commands")
        self.modrinth_projects = pick_list("modrinth_projects", "MODRINTH_PROJECTS", "modrinth_projects")

        ops = os.getenv("OPS_LIST")
        self.ops_list = (
            pulumi.Output.secret(ops) if ops else esc.require_secret("ops_list")
        ).apply(json.loads)

        self.noip_username = esc.get_secret("noip_username")
        self.noip_password = esc.get_secret("noip_password")
        self.noip_hostname = esc.get_secret("noip_hostname")
