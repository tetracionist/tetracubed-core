"""Run with: uv run python -m unittest discover tests"""
import base64
import hashlib
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["JWT_SECRET_KEY"] = "test-secret-that-is-long-enough-for-hs256"
os.environ["USERS_DB"] = '{"alex": {"username": "alex", "hashed_password": "x"}}'
os.environ["DISCORD_WEBHOOK_URL"] = ""

import requests
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import backups
import logs
import main
import mod_link
import mod_server
import mods
import operations
import players
import provision
import sharing
import updates
import usage
import watcher
from infrastructure.data.datasync_provider import DataSyncExecutionProvider
from infrastructure.ecs import ecs_service_provider
from worlds import World, load_worlds

REAL_LOAD = sharing._load


def worlds_from(data: dict) -> dict[str, World]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "worlds.json"
        path.write_text(json.dumps(data))
        return load_worlds(path)


class WorldsTest(unittest.TestCase):
    def test_repo_file_is_valid_and_every_world_has_its_own_folder(self):
        self.assertEqual(load_worlds()["tetracubed"].s3_prefix, "/worlds/tetracubed/")

    def test_each_world_gets_its_own_folder(self):
        self.assertEqual(worlds_from({"a": {}})["a"].s3_prefix, "/worlds/a/")

    def test_rejects_shared_folder_shared_hostname_typo_and_bad_name(self):
        for bad in (
            {"a": {"s3_prefix": "x"}, "b": {"s3_prefix": "/x/"}},
            {"a": {"hostname": "h"}, "b": {"hostname": "h"}},
            {"a": {"memroy": 1}},
            {"../a": {}},
            {"a": {}, "b": {"shares": "a"}},
        ):
            with self.subTest(bad), self.assertRaises(ValueError):
                worlds_from(bad)


class StopServiceTest(unittest.TestCase):
    def test_waits_for_tasks_that_are_still_stopping(self):
        ecs = mock.Mock()
        ecs.exceptions.ServiceNotActiveException = KeyError
        ecs.exceptions.ServiceNotFoundException = KeyError
        ecs.exceptions.ClusterNotFoundException = KeyError
        ecs.list_tasks.side_effect = lambda desiredStatus, **_: {
            "taskArns": ["t"] if desiredStatus == "STOPPED" else []
        }
        ecs.describe_tasks.side_effect = [
            {"tasks": [{"lastStatus": s}]} for s in ("DEACTIVATING", "STOPPING", "STOPPED")
        ]
        with mock.patch.object(ecs_service_provider.boto3, "client", return_value=ecs):
            ecs_service_provider.stop_service("c", "s", poll=0)
        self.assertEqual(ecs.describe_tasks.call_count, 3)


class SaveStepTest(unittest.TestCase):
    def setUp(self):
        self.provider = DataSyncExecutionProvider()
        self.inputs = {"task_arn": "arn", "task_name": "save", "run_on_create": False,
                       "run_on_delete": True, "cluster_name": None, "service_name": None}
        self.enterContext(mock.patch.object(DataSyncExecutionProvider, "_execute_task"))

    def test_still_saves_after_being_updated(self):
        made = self.provider.create(self.inputs)
        self.assertFalse(self.provider.diff(made.id, made.outs, self.inputs).changes)
        updated = self.provider.update(made.id, made.outs, {**self.inputs, "task_arn": "new"})
        self.provider._execute_task.assert_not_called()
        self.provider.delete(made.id, updated.outs)
        self.provider._execute_task.assert_called_once_with("new", "save", "DELETE")

    def test_refuses_to_delete_a_world_it_has_no_record_of(self):
        made = self.provider.create(self.inputs)
        with self.assertRaises(Exception):
            self.provider.delete(made.id, {})
        self.assertTrue(self.provider.diff(made.id, {}, self.inputs).changes)  # a start repairs it


class ModJarTest(unittest.TestCase):
    def find(self, version, **response):
        with mock.patch.object(mod_link.requests, "get", **response):
            return mod_link.mod_jar(version)

    def test_picks_the_exact_minecraft_version(self):
        names = ("1.21.10", "26.4.1", "26.4")
        release = mock.Mock(json=lambda: {"assets": [
            {"name": f"tetracubed-core-0.1.0+{n}.jar", "browser_download_url": n} for n in names
        ]})
        for name in names:
            self.assertEqual(self.find(name, return_value=release), name)
        for missing in ("1.21.1", "6.4", "LATEST", None):
            self.assertIsNone(self.find(missing, return_value=release))

    def test_github_being_down_does_not_stop_a_world_starting(self):
        self.assertIsNone(self.find("26.4", side_effect=mod_link.requests.ConnectionError))


class BringOverTest(unittest.TestCase):
    """Stacks are moved from the project's old name. See provision.bring_over."""

    def stacks(self, old, new):
        """Each is None (no such stack) or the URNs it holds."""
        made = {}
        def select(stack_name, project_name, program, work_dir=None):
            held = old if project_name == provision.OLD_PROJECT else new
            if held is None:
                raise provision.auto.StackNotFoundError(mock.Mock(stderr="", stdout="", code=1))
            stack = made.setdefault(project_name, mock.Mock())
            stack.export_stack.return_value.deployment = {"resources": [{"urn": urn, "custom": True, "type": "aws:s3:Bucket"} for urn in held]}
            stack.workspace.pulumi_command.run.return_value.stdout = "org/tetracubed-api/backups\n"
            return stack
        self.enterContext(mock.patch.object(provision.auto, "select_stack", select))
        self.enterContext(mock.patch.object(provision, "_brought_over", set()))
        return made

    def test_a_stack_left_under_the_old_name_is_moved(self):
        made = self.stacks(old=["urn:pulumi:backups::tetracubed-api::aws:s3:Bucket::b"], new=None)
        provision.bring_over("backups")
        made["tetracubed-api"].rename.assert_called_once_with("org/tetracubed/backups")

    def test_the_moved_stack_answering_to_its_old_name_is_left_alone(self):
        """Seen live: the old name led to the stack already in use, and backups stopped."""
        urns = ["urn:pulumi:backups::tetracubed::aws:s3:Bucket::b"]
        made = self.stacks(old=urns, new=urns)
        provision.bring_over("backups")
        self.assertFalse(made["tetracubed-api"].rename.called or made["tetracubed"].workspace.remove_stack.called)

    def test_resources_under_both_names_are_never_guessed_at(self):
        self.stacks(old=["urn:pulumi:backups::tetracubed-api::aws:s3:Bucket::b"], new=["urn:pulumi:backups::tetracubed::aws:s3:Bucket::b"])
        with self.assertRaises(RuntimeError):
            provision.bring_over("backups")


class MatchHomeTest(unittest.TestCase):
    """Seen live: a paired world started on our usual version, and the mod refused the world."""

    def test_a_paired_world_takes_the_home_servers_minecraft_version(self):
        twin = World(name="sams-ecs", shares="sams", minecraft_version="26.2")
        with mock.patch.object(sharing, "_load", return_value=sharing.Record(version=3, minecraft="26.4.1")) as load:
            provision.match_home(twin)
            load.assert_called_once_with("sams")
        self.assertEqual(twin.minecraft_version, "26.4.1")

    def test_a_paired_world_gets_the_home_servers_mods_and_none_of_ours(self):
        """ESC holds the main world's mods and game rules. They'd change someone else's world."""
        known = {"sams": {"tried": time.time(), "mods": [
            {"id": "lithium", "name": "Lithium", "modrinth": {"project": "gvQqBUqZ", "version": "v1"}},
            {"id": "samsmod", "name": "Sam's Mod", "modrinth": False},
            {"id": "unchecked", "name": "Unchecked", "modrinth": None},
            {"id": "fabric-api", "name": "Fabric API", "modrinth": {"project": "P7dR8mSH", "version": "v2"}},
            {"id": "tetracubed-core", "name": "Tetracubed Core", "modrinth": False}]}}
        twin = World(name="sams-ecs", shares="sams")
        with mock.patch.object(sharing, "_load", return_value=sharing.Record(version=3, minecraft="26.4.1")), \
                mock.patch.object(mods, "_known", known), mock.patch.object(mods, "_loaded", True):
            provision.match_home(twin)
            self.assertEqual(mods.for_a_twin("nobody"), ([], []))
        self.assertEqual((twin.modrinth_projects, twin.startup_commands), (["gvQqBUqZ:v1"], []))
        chosen = World(name="sams-ecs", shares="sams", modrinth_projects=["lithium"], startup_commands=["say hi"])
        with mock.patch.object(sharing, "_load", return_value=sharing.Record(version=3, minecraft="26.4.1")):
            provision.match_home(chosen)
        self.assertEqual((chosen.modrinth_projects, chosen.startup_commands), (["lithium"], ["say hi"]))  # set on purpose

    def test_other_worlds_are_left_alone_and_never_ask(self):
        own = World(name="creative", minecraft_version="26.2")
        with mock.patch.object(sharing, "_load") as load:
            provision.match_home(own)
        self.assertEqual((own.minecraft_version, load.called), ("26.2", False))
        self.assertEqual((own.modrinth_projects, own.startup_commands), (None, None))  # so ESC still applies

    def test_a_world_never_handed_over_keeps_its_own_setting(self):
        twin = World(name="sams-ecs", shares="sams", minecraft_version="26.2")
        with mock.patch.object(sharing, "_load", return_value=sharing.Record()):
            provision.match_home(twin)
        self.assertEqual(twin.minecraft_version, "26.2")


class EscEnvironmentTest(unittest.TestCase):
    """The environment was made under the project's old name. A new one takes over once it's ready."""

    def choose(self, environments):
        def run(command, **_):
            found = environments.get(command[3])
            return mock.Mock(returncode=0 if found is not None else 1, stdout=json.dumps(found or {}))
        with mock.patch.object(provision, "_esc", None), mock.patch.object(provision.subprocess, "run", run):
            return provision.esc_environment()

    def test_the_old_one_is_used_until_a_new_one_is_complete(self):
        whole = {"pulumiConfig": {"tetracubed:s3_bucket_name": "b"}, "environmentVariables": {"AWS_ACCESS_KEY_ID": "k"}}
        self.assertEqual(self.choose({}), "tetracubed-api/dev")
        self.assertEqual(self.choose({"tetracubed/dev": whole}), "tetracubed/dev")
        self.assertEqual(self.choose({"tetracubed/dev": whole, "tetracubed/prod": whole}), "tetracubed/prod")
        old_names = {**whole, "pulumiConfig": {"tetracubed-api:s3_bucket_name": "b"}}   # copied over, not yet renamed
        self.assertEqual(self.choose({"tetracubed/prod": old_names}), "tetracubed/prod")
        for half in ({"pulumiConfig": whole["pulumiConfig"]}, {"environmentVariables": whole["environmentVariables"]}, {}):
            self.assertEqual(self.choose({"tetracubed/prod": half}), "tetracubed-api/dev", half)  # would break every world

    def test_a_stack_ends_up_with_exactly_one_of_ours(self):
        stack = mock.Mock()
        stack.list_environments.return_value = ["tetracubed-api/dev", "someone/elses"]
        with mock.patch.object(provision, "bring_over"), mock.patch.object(provision.auto, "create_or_select_stack", return_value=stack), \
                mock.patch.object(provision, "esc_environment", return_value="tetracubed/prod"):
            provision.open_stack("base", lambda: None)
        stack.remove_environment.assert_called_once_with("tetracubed-api/dev")
        stack.add_environments.assert_called_once_with("tetracubed/prod")


class LogsExpireTest(unittest.TestCase):
    def test_server_logs_are_set_to_expire_and_a_refusal_never_fails_a_start(self):
        import boto3
        with mock.patch.object(provision, "aws_keys", return_value={}), mock.patch.object(boto3, "client") as client:
            provision.expire_logs()
            client.return_value.put_retention_policy.assert_called_once_with(logGroupName="/ecs/minecraft", retentionInDays=30)
            client.return_value.put_retention_policy.side_effect = RuntimeError("AccessDenied")
            provision.expire_logs()  # logged, and nothing more
        with mock.patch.object(provision, "aws_keys", side_effect=RuntimeError("no ESC")):
            provision.expire_logs()


class WorldStateTest(unittest.TestCase):
    def state(self, *names):
        urns = [f"urn:pulumi:world-a::tetracubed-api::some:Type::{name}" for name in names]
        with mock.patch.object(provision, "resource_urns", return_value=urns):
            return provision.world_state(None)

    def test_state_comes_from_what_exists(self):
        self.assertEqual(self.state(), "stopped")
        self.assertEqual(self.state("a-efs"), "stopped")  # never finished loading
        self.assertEqual(self.state("s3-to-efs-auto"), "paused")
        self.assertEqual(self.state("s3-to-efs-auto", "efs-to-s3-auto", "ecs-service-manager"), "running")


class WatcherTest(unittest.TestCase):
    """Runs check() once a minute on a made-up clock."""

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(usage, "FILE", folder / "usage.json"))
        mod_link._health.clear()
        operations._latest.clear()
        watcher._watches.clear()
        self.world = World(name="a")
        self.minute, self.players, self.done = 0, 0, []
        self.status, self.error = watcher.Status("running", "1.2.3.4"), None
        self.enterContext(mock.patch.object(watcher, "ask_pulumi", side_effect=lambda _: self.status))
        self.enterContext(mock.patch.object(players, "ping", side_effect=self.ping))
        self.enterContext(mock.patch.object(watcher.mod_link, "notify"))
        self.enterContext(mock.patch.object(operations, "provision", side_effect=self.provision))

    def ping(self, _):
        if self.players is None:
            raise TimeoutError
        return players.Players(online=self.players, max=20, names=[])

    def provision(self, action, name):
        self.done.append((self.minute, action))
        if self.error:
            return {"error": self.error}
        if action != "start":
            self.status = watcher.Status("stopped")
        return {}

    def run_for(self, minutes):
        for _ in range(minutes):
            watcher.check(self.world, 1000 + self.minute * 60)
            if operation := operations.latest("a"):
                operation.done.wait(2)
            self.minute += 1

    def test_pauses_once_after_the_full_time_empty(self):
        self.run_for(60)
        self.assertEqual(self.done, [(15, "pause")])

    def test_someone_playing_restarts_the_clock(self):
        self.run_for(14)
        self.players = 1
        self.run_for(30)
        self.assertEqual(self.done, [])
        self.players = 0
        self.run_for(16)
        self.assertEqual(self.done, [(59, "pause")])

    def test_can_be_turned_off(self):
        self.world.pause_minutes = 0
        self.run_for(60)
        self.assertEqual(self.done, [])

    def test_unreachable_is_repaired_once_then_paused(self):
        self.players = None
        self.run_for(60)
        self.assertEqual(self.done, [(5, "start"), (30, "pause")])

    def test_repair_that_works_keeps_it_running(self):
        self.players = None
        self.run_for(6)
        self.players = 2
        self.run_for(60)
        self.assertEqual(self.done, [(5, "start")])

    def test_failed_pause_is_retried_hourly_not_every_minute(self):
        self.error = "nope"
        self.run_for(130)
        self.assertEqual(self.done, [(15, "pause"), (75, "pause")])

    def test_a_new_start_gets_the_full_time(self):
        self.run_for(10)
        operations.submit(self.world, "start").done.wait(2)
        self.run_for(15)
        self.assertEqual(self.done, [(10, "start")])

    def test_paused_world_is_stopped_fully_after_a_week(self):
        now = datetime.now(timezone.utc)
        self.status = watcher.Status("paused", paused_since=now - timedelta(days=6, hours=23))
        self.run_for(20)
        self.assertEqual(self.done, [])
        self.status = watcher.Status("paused", paused_since=now - timedelta(days=7))
        self.run_for(20)
        self.assertEqual([action for _, action in self.done], ["stop"])

    def test_pulumi_being_down_is_not_mistaken_for_an_empty_server(self):
        with mock.patch.object(watcher, "ask_pulumi", side_effect=RuntimeError) as asked:
            self.run_for(20)
        self.assertEqual((self.done, asked.call_count), ([], 10))

    def test_players_the_mod_can_see_keep_an_unreachable_server_up(self):
        self.players = None
        report = mod_link.Report(players=["Sam"])
        with mock.patch.object(mod_link, "current", return_value=report):
            self.run_for(60)
        self.assertEqual(self.done, [(5, "start")])

    def test_logs_a_server_coming_online_but_not_every_blip_or_restart(self):
        watcher._missed.clear()
        said = []
        with mock.patch.object(watcher.logger, "info", side_effect=said.append), \
                mock.patch.object(players, "current") as current:
            self.run_for(1)
            for online in (True, False, True, False, False, False, False, True, True):
                current.return_value = online or None
                watcher.announce(self.world)
            watcher._missed.clear()
            for online in (False, True):
                current.return_value = online or None
                watcher.announce(self.world)
        said = [line for line in said if "line" in line]
        name = self.world.name
        self.assertEqual(said, [f"🔴 {name} is offline", f"🟢 {name} is online", f"🟢 {name} is online"])

    def test_adds_up_running_time_and_cost(self):
        self.players = 1
        self.run_for(61)  # an hour between the first check and the last
        total = usage.this_month(self.world)
        self.assertEqual(total["hours"], 1.0)
        self.assertAlmostEqual(total["cost"], 4 * usage.VCPU_HOUR + 16 * usage.GB_HOUR + usage.IPV4_HOUR, places=2)
        self.status = watcher.Status("paused")
        self.minute += 600  # a long gap, such as this API being off, isn't counted
        self.run_for(30)
        self.assertEqual(usage.this_month(self.world)["hours"], 1.0)

    def test_a_server_that_vanishes_is_called_a_crash_only_if_it_did_not_say_goodbye(self):
        name, said = self.world.name, []
        def went_offline(**last_report):
            watcher._missed[name] = 0
            if last_report:
                mod_link._check_health(name, mod_link.Report(**last_report), 0)
            with mock.patch.object(players, "current", return_value=None):
                for _ in range(watcher.MISSES):
                    watcher.announce(self.world)
        with mock.patch.object(watcher.logger, "info", side_effect=said.append), \
                mock.patch.object(watcher.logger, "warning", side_effect=said.append):
            self.run_for(1)
            went_offline()                                              # no mod, or an old one
            went_offline(mod_version="0.5.0")                           # vanished
            went_offline(mod_version="0.5.0", events=[{"type": "stopped"}])  # shut down properly
        said = [line.split(name)[1][:28] for line in said if name in line and "line" in line]
        self.assertEqual(said, [" is offline", " went offline without shutti", " is offline"])

    def test_the_old_stack_is_left_alone(self):
        self.status.legacy = True
        self.run_for(60)
        self.assertEqual(self.done, [])


REAL_MIRROR = backups.mirror  # tests replace it, except the one about it


class FakeS3:
    """Just enough S3 for backups.py. objects maps key -> (time, contents)."""

    exceptions = mock.Mock(NoSuchKey=KeyError)

    def __init__(self):
        self.objects, self.links, self.copies = {}, [], []

    def get_paginator(self, _):
        return mock.Mock(paginate=lambda Bucket, Prefix: [{"Contents": [
            {"Key": k, "LastModified": t, "Size": len(body)}
            for k, (t, body) in self.objects.items() if k.startswith(Prefix)
        ]}])

    def generate_presigned_url(self, method, Params, ExpiresIn):
        self.links.append(Params)
        return f"{method}:{Params['Key']}"

    def put_object(self, Key, Body, **_):
        self.objects[Key] = (datetime.now(timezone.utc), Body)

    def get_object(self, Key, **_):
        return {"Body": mock.Mock(read=lambda: self.objects[Key][1])}

    def delete_object(self, Key, **_):
        del self.objects[Key]

    def delete_objects(self, Delete, **_):
        for item in Delete["Objects"]:
            del self.objects[item["Key"]]

    def copy_object(self, Key, CopySource, **_):
        self.copies.append(Key)
        self.objects[Key] = (datetime.now(timezone.utc), self.objects[CopySource["Key"]][1])


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class BackupsTest(unittest.TestCase):
    def setUp(self):
        backups._states.clear()
        backups._files.clear()
        mod_link._commands.clear()
        self.s3 = FakeS3()
        self.enterContext(mock.patch.object(backups, "_s3", return_value=(self.s3, "bucket")))
        self.enterContext(mock.patch.object(mod_link, "notify"))
        self.enterContext(mock.patch.object(backups, "mirror"))  # has a test of its own
        self.world = World(name="friend", external=True, backup_hours=24)

    def back_up(self, files, days_ago=0, kind=None, upload=True, world=None):
        """files maps path -> contents. Returns the hashes that had to be uploaded."""
        world = world or self.world
        backups.state(world).asked = True
        listed = {path: [sha(text), len(text)] for path, text in files.items()}
        needed = backups.begin(world, listed)["upload"]
        if kind:
            backups.state(world).upload["kind"] = kind
        when = datetime.now(timezone.utc) - timedelta(days=days_ago)
        for key in backups.upload_links(world, needed).values() if upload else ():
            text = next(text for text in files.values() if sha(text) in key)
            self.s3.objects[key.split(":")[1]] = (when, text.encode())
        name = backups.finish(world)
        self.s3.objects[f"{world.name}/{name}"] = (when, self.s3.objects.pop(f"{world.name}/{name}")[1])
        self.s3.objects[f"{world.name}/{kind or 'x'}-{days_ago}.json"] = self.s3.objects.pop(f"{world.name}/{name}")
        return needed

    def stored(self, prefix="friend/files/"):
        return {key for key in self.s3.objects if key.startswith(prefix)}

    def test_only_changed_files_are_uploaded(self):
        first = self.back_up({"world/level.dat": "a", "world/region/r.0.0.mca": "b", "ops.json": "[]"}, kind="daily")
        self.assertEqual(len(first), 3)
        second = self.back_up({"world/level.dat": "a2", "world/region/r.0.0.mca": "b", "ops.json": "[]"}, kind="weekly")
        self.assertEqual(second, [sha("a2")])
        self.assertEqual(backups.files_in(self.world, "daily-0.json")["world/level.dat"], [sha("a"), 1])
        links = backups.download_links(self.world, "weekly-0.json", [sha("a2")])
        self.assertEqual(links, {sha("a2"): f"get_object:friend/files/{sha('a2')}"})
        with self.assertRaises(backups.BackupError):
            backups.download_links(self.world, "weekly-0.json", [sha("a")])  # not in that backup

    def test_a_mod_found_nowhere_else_is_backed_up_but_never_installed(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(mods, "FILE", folder / "mods.json"))
        self.enterContext(mock.patch.object(mods, "_known", {}))
        self.enterContext(mock.patch.object(mods, "_loaded", True))
        self.enterContext(mock.patch.object(mods, "threading", mock.Mock(Thread=lambda target, args, daemon: mock.Mock(start=lambda: target(*args)))))
        jar = lambda id, file, sha1: mods.Mod(id=id, name=id.title(), version="1.0", file=file, sha1=sha1 * 40)
        listed = [jar("lithium", "lithium.jar", "a"), jar("friendmod", "friend mod.jar", "b"),
                  jar("tetracubed-core", "tetracubed-core-0.5.2+26.2.jar", "c")]

        # Modrinth can't be reached: nothing is assumed to be custom
        with mock.patch.object(mods.requests, "post", side_effect=mods.requests.ConnectionError):
            mods.reported("friend", listed)
        self.assertEqual({mod["source"] for mod in mods.of("friend")}, {"unknown", "github"})
        self.assertEqual(mods.to_back_up("friend"), [])

        # It answers: it has lithium, and has never heard of the other two
        answer = mock.Mock(json=lambda: {"a" * 40: {"project_id": "gvQqBUqZ", "id": "v1"}})
        with mock.patch.object(mods.requests, "post", return_value=answer) as asked:
            mods._known["friend"]["tried"] = 0
            self.assertEqual(mods.to_back_up("friend"), ["friend mod.jar"])
            self.assertEqual(asked.call_args.kwargs["json"], {"hashes": ["b" * 40, "a" * 40, "c" * 40], "algorithm": "sha1"})
            mods.reported("friend", listed)                     # the server restarts with the same mods
            self.assertEqual(asked.call_count, 1)               # so nothing new to ask
        self.assertEqual({mod["name"]: mod["source"] for mod in mods.of("friend")},
                         {"Friendmod": "custom", "Lithium": "modrinth", "Tetracubed-Core": "github"})
        self.assertEqual(json.loads((folder / "mods.json").read_text())["friend"]["mods"][1]["modrinth"],
                         {"project": "gvQqBUqZ", "version": "v1"})

        # The next backup asks for that jar, and takes it
        backups.state(self.world).asked = False
        backups._ask(self.world, backups.state(self.world))
        self.assertEqual(mod_link._commands["friend"][-1]["jars"], ["friend mod.jar"])
        self.back_up({"world/level.dat": "a", "mods/friend mod.jar": "jar"}, kind="daily")
        self.assertEqual(backups.files_in(self.world, "daily-0.json")["mods/friend mod.jar"], [sha("jar"), 3])
        # A server installing that backup is never offered the jar
        self.assertEqual(set(backups.world_files(self.world, "daily-0.json")), {"world/level.dat"})
        with self.assertRaises(backups.BackupError):
            backups.download_links(self.world, "daily-0.json", [sha("jar")])
        for bad in ("mods/other.jar", "mods/sub/friend mod.jar", "config/friend mod.jar"):  # only the one asked for
            backups.state(self.world).asked = True
            with self.assertRaises(backups.BackupError, msg=bad):
                backups.begin(self.world, {"world/level.dat": [sha("a"), 1], bad: [sha("jar"), 3]})
        # And it's kept while a backup holds it
        backups.state(self.world).jars = ["friend mod.jar"]
        self.back_up({"world/level.dat": "b", "mods/friend mod.jar": "jar"}, kind="weekly")
        self.assertIn(f"friend/files/{sha('jar')}", self.stored())
        mods.forget("friend")
        self.assertIsNone(mods.of("friend"))

    def test_links_name_the_buckets_own_region(self):
        """S3's general address redirects for a new bucket, and an upload can't follow a redirect."""
        client = backups._client("eu-west-2", {"aws_access_key_id": "a", "aws_secret_access_key": "b"})
        put = client.generate_presigned_url("put_object", ExpiresIn=60, Params={
            "Bucket": "tetracubed-backups-abc", "Key": "friend/files/x", "ContentLength": 3,
            "ChecksumSHA256": base64.b64encode(bytes(32)).decode()})
        self.assertTrue(put.startswith("https://tetracubed-backups-abc.s3.eu-west-2.amazonaws.com/friend/files/x?"), put[:80])
        self.assertIn("X-Amz-Algorithm=AWS4-HMAC-SHA256", put)
        signed = put.split("X-Amz-SignedHeaders=")[1].split("&")[0]
        self.assertEqual(signed, "content-length%3Bhost%3Bx-amz-checksum-sha256")  # exactly what the mod sends
        get = client.generate_presigned_url("get_object", ExpiresIn=60, Params={"Bucket": "tetracubed-backups-abc", "Key": "k"})
        self.assertTrue(get.startswith("https://tetracubed-backups-abc.s3.eu-west-2.amazonaws.com/k?"))

    def test_the_newest_backup_is_also_laid_out_under_its_real_file_names(self):
        mirror = REAL_MIRROR
        latest = lambda: {key.removeprefix("friend/latest/"): body.decode() for key, (_, body) in self.s3.objects.items()
                          if key.startswith("friend/latest/")}
        first = {"world/level.dat": "a", "world/region/r.0.0.mca": "b", "ops.json": "[]", "mods/friend mod.jar": "jar"}
        backups.state(self.world).jars = ["friend mod.jar"]
        self.back_up(first, kind="daily")
        mirror(self.world, {path: [sha(text), len(text)] for path, text in first.items()})
        self.assertEqual(latest(), first)
        self.assertEqual(len(self.s3.copies), 4)

        second = {"world/level.dat": "a2", "world/region/r.0.0.mca": "b", "ops.json": "[]", "world/new.dat": "n"}
        self.back_up(second, kind="weekly")
        del self.s3.objects["friend/latest/ops.json"]          # someone tidied it away by hand
        self.s3.copies.clear()
        mirror(self.world, {path: [sha(text), len(text)] for path, text in second.items()})
        self.assertEqual(latest(), second)                      # changed, new and missing are copied; the removed mod is gone
        self.assertEqual(sorted(self.s3.copies), ["friend/latest/ops.json", "friend/latest/world/level.dat", "friend/latest/world/new.dat"])
        # It never gets in the way of the backups themselves
        self.assertEqual({b["name"] for b in backups.list_backups(self.world)}, {"daily-0.json", "weekly-0.json"})
        self.assertEqual(backups.files_in(self.world, "daily-0.json")["world/level.dat"], [sha("a"), 1])
        with mock.patch.object(self.s3, "copy_object", side_effect=RuntimeError):
            mirror(self.world, {"world/level.dat": [sha("a"), 1]})   # a failure is only logged

    def test_reports_never_wait_while_storage_is_slow(self):
        """Creating the bucket takes minutes. Reports held up that long pile up until the API refuses everyone."""
        slow, entered = threading.Event(), threading.Event()
        def objects(prefix, real=backups._objects):
            entered.set()
            slow.wait(5)
            return real(prefix)
        backups.state(self.world).asked = True
        with mock.patch.object(backups, "_objects", objects):
            begin = threading.Thread(target=backups.begin, args=(self.world, {"world/level.dat": [sha("a"), 1]}))
            begin.start()
            entered.wait(2)
            started = time.monotonic()
            backups.on_report(self.world, mod_link.Report(players=["Sam"]))
            self.assertLess(time.monotonic() - started, 0.5)
            slow.set()
            begin.join(5)
        self.assertEqual(backups.state(self.world).upload["missing"], {sha("a"): 1})
        backups.state(self.world).lock.acquire()     # and if something does hold it, a report moves on
        started = time.monotonic()
        backups.on_report(self.world, mod_link.Report())
        self.assertLess(time.monotonic() - started, 0.5)
        backups.state(self.world).lock.release()

    def test_old_backups_go_by_count_and_their_unused_files_with_them(self):
        other = World(name="friend-two", external=True, backup_hours=24)
        self.back_up({"world/level.dat": "theirs"}, days_ago=999, kind="daily", world=other)
        for day in range(9, 0, -1):
            self.back_up({"world/level.dat": f"day {day}", "world/same": "same"}, days_ago=day, kind="daily")
        for day in (300, 200, 100, 3):  # old, but still among the newest four
            self.back_up({"world/level.dat": f"week {day}"}, days_ago=day, kind="weekly")
        self.back_up({"world/level.dat": "today", "world/same": "same"}, kind="daily")
        names = self.stored("friend/daily") | self.stored("friend/weekly")
        self.assertEqual(sum("daily" in name for name in names), 7)
        self.assertNotIn("friend/daily-7.json", names)
        self.assertEqual(sum("weekly" in name for name in names), 4)
        self.assertNotIn(f"friend/files/{sha('day 8')}", self.stored())
        for kept in ("day 6", "week 300", "same", "today"):
            self.assertIn(f"friend/files/{sha(kept)}", self.stored())
        self.assertEqual(len(self.stored("friend-two/")), 2)

    def test_incomplete_upload_is_rejected_and_nothing_is_recorded_or_deleted(self):
        for day in range(9, 0, -1):
            self.back_up({"world/level.dat": f"day {day}"}, days_ago=day, kind="daily")
        before = set(self.s3.objects)
        with self.assertRaises(backups.BackupError):
            self.back_up({"world/level.dat": "new"}, upload=False)
        self.assertEqual(set(self.s3.objects), before)
        self.assertTrue(backups.state(self.world).played)

    def test_uploads_must_be_requested_safe_and_within_the_limit(self):
        good = {"world/level.dat": [sha("a"), 1]}
        with self.assertRaises(backups.BackupError):
            backups.begin(self.world, good)
        for bad in (
            {"world/../../etc/passwd": [sha("a"), 1]}, {"/world/x": [sha("a"), 1]}, {"mods/x.jar": [sha("a"), 1]},
            {"world/x": ["../x", 1]}, {"world/x": [sha("a"), 21 * 10**9]}, {},
        ):
            backups.state(self.world).asked = True
            with self.subTest(bad), self.assertRaises(backups.BackupError):
                backups.begin(self.world, bad)

    def test_links_only_accept_the_agreed_contents(self):
        backups.state(self.world).asked = True
        backups.begin(self.world, {"world/level.dat": [sha("abc"), 3]})
        backups.upload_links(self.world, [sha("abc")])
        self.assertEqual(self.s3.links[-1]["ContentLength"], 3)
        self.assertEqual(base64.b64decode(self.s3.links[-1]["ChecksumSHA256"]).hex(), sha("abc"))
        with self.assertRaises(backups.BackupError):
            backups.upload_links(self.world, [sha("other")])

    def test_a_file_being_uploaded_elsewhere_is_not_removed(self):
        self.s3.objects[f"friend/files/{sha('in progress')}"] = (datetime.now(timezone.utc), b"x")
        self.back_up({"world/level.dat": "a"}, kind="daily")
        self.assertIn(f"friend/files/{sha('in progress')}", self.stored())

    def asked(self, **report):
        """Send a report and see whether the mod is told to back up."""
        backups.on_report(self.world, mod_link.Report(**report))
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon:
                thread.join(1)
        backups.on_report(self.world, mod_link.Report(**report))
        return bool(mod_link._commands.pop("friend", []))

    def test_backs_up_when_due_but_only_if_someone_has_played(self):
        self.assertTrue(self.asked())        # never backed up
        self.assertFalse(self.asked())       # asked already; wait before retrying
        self.back_up({"world/level.dat": "a"})
        s = backups.state(self.world)
        s.next_try = datetime.now(timezone.utc)
        self.assertFalse(self.asked(players=["Sam"]))  # too soon
        s.last -= timedelta(days=2)
        s.played = False
        self.assertFalse(self.asked())       # nothing has changed
        self.assertTrue(self.asked(players=["Sam"]))

    def test_failed_upload_is_retried(self):
        backups.state(self.world).asked = True
        backups.begin(self.world, {"world/level.dat": [sha("a"), 1]})  # and never finished
        self.assertTrue(self.asked())


class SharingTest(unittest.TestCase):
    def setUp(self):
        sharing._logged.clear()
        backups._grants.clear()
        operations._latest.clear()
        self.record = sharing.Record()
        self.enterContext(mock.patch.object(sharing, "_load", side_effect=lambda _: self.record.model_copy()))
        self.enterContext(mock.patch.object(sharing, "_save", side_effect=lambda _, r: setattr(self, "record", r)))
        self.submit = self.enterContext(mock.patch.object(operations, "submit"))
        self.worlds = worlds_from({"home": {"external": True}, "away": {"shares": "home"}})

    def open(self, name, version=None, held=False, minecraft="26.2", mods=("fabric-api", "create")):
        return sharing.open_world(self.worlds[name], self.worlds, sharing.Opening(
            version=version, held=held, minecraft=minecraft, mods=list(mods)))

    def upload(self, name, file):
        return sharing.uploaded(self.worlds[name], file, "26.2", ["create"], True)

    def test_a_world_goes_there_and_back(self):
        self.assertFalse(self.open("away")["open"])  # nothing shared yet
        self.assertNotIn("download", self.open("home"))
        with self.assertRaises(sharing.NotYours):
            sharing.check_start(self.worlds["away"])  # no link for the mod
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        with self.assertRaises(sharing.NotYours):
            sharing.check_start(self.worlds["away"])
        with self.assertRaises(sharing.NotYours):
            self.upload("away", "wrong.zip")
        self.assertEqual(self.upload("home", "1.zip"), 1)
        sharing.check_start(self.worlds["away"])
        self.assertTrue(self.open("away")["download"])

        self.submit.reset_mock()
        self.assertFalse(self.open("home", version=1)["open"])  # and asks for it back
        self.submit.assert_called_once_with(self.worlds["away"], "pause")
        self.assertEqual(self.upload("away", "2.zip"), 2)
        self.assertTrue(self.open("home", version=1)["download"])
        self.assertEqual(backups.granted(self.worlds["home"]), "2.zip")  # what it may download
        self.assertEqual(self.record.holder, "home")

    def test_the_newest_copy_is_never_replaced(self):
        self.record = sharing.Record(holder="home", version=3, file="3.zip")
        self.assertNotIn("download", self.open("home", version=3, held=True))  # after a crash
        self.assertFalse(self.open("away", version=3)["open"])
        self.record.holder = None
        self.assertNotIn("download", self.open("home", version=3))             # already up to date

    def test_a_world_opened_while_the_api_was_offline(self):
        claim = lambda **copy: sharing.open_world(self.worlds["home"], self.worlds, sharing.Opening(
            minecraft="26.2", held=True, running=True, **copy))
        self.assertTrue(claim()["open"])  # never shared before
        self.assertEqual(self.record.holder, "home")
        self.record = sharing.Record(version=3, file="3.zip")
        self.assertTrue(claim(version=3)["open"])
        for elsewhere in (sharing.Record(holder="away", version=3), sharing.Record(version=4)):
            self.record = elsewhere
            self.assertFalse(claim(version=3)["open"])
            self.assertIs(self.record, elsewhere)  # untouched
        self.submit.assert_not_called()

    def test_a_download_that_failed_is_offered_again(self):
        self.record = sharing.Record(holder="home", version=3, file="3.zip")
        self.assertTrue(self.open("home", version=2)["download"])

    def test_ecs_must_match_home(self):
        self.record = sharing.Record(version=1, file="1.zip", minecraft="26.2", content=["create"])
        self.assertIn("Minecraft", self.open("away", minecraft="26.3")["reason"])
        self.assertIn("create", self.open("away", mods=["fabric-api"])["reason"])
        self.assertIsNone(self.record.holder)
        self.submit.assert_called_with(self.worlds["away"], "stop")
        self.assertTrue(self.open("away")["open"])

    def test_a_closing_ecs_server_cannot_take_the_world_again(self):
        self.record = sharing.Record(version=1, file="1.zip", minecraft="26.2")
        operations._latest["away"] = operations.Operation("pause")
        self.assertFalse(self.open("away", version=1)["open"])

    def test_a_failed_hand_back_waits_for_a_person(self):
        self.record = sharing.Record(holder="away", version=1, file="1.zip")
        failed = operations._latest["away"] = operations.Operation("pause")
        failed.done.set()
        self.assertFalse(self.open("home", version=1)["open"])
        self.submit.assert_not_called()

    def test_unreadable_record_is_not_mistaken_for_a_free_world(self):
        s3 = mock.Mock()
        s3.get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        with mock.patch.object(backups, "_s3", return_value=(s3, "b")), self.assertRaises(ClientError):
            REAL_LOAD("home")


class OneAtATimeTest(unittest.TestCase):
    def test_pulumi_jobs_wait_their_turn(self):
        running, most = [], []
        def job(*_, **__):
            running.append(1)
            most.append(len(running))
            time.sleep(0.05)
            running.pop()
            return mock.Mock(returncode=0)
        with mock.patch.object(operations.subprocess, "run", side_effect=job):
            threads = [threading.Thread(target=operations.provision, args=("start", w)) for w in "abc"]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(most, [1, 1, 1])


class UpdatesTest(unittest.TestCase):
    OFFER = {"version": "0.6.0", "file": "tetracubed-core-0.6.0+26.2.jar", "url": "https://x/a.jar", "sha256": "ab" * 32}

    def setUp(self):
        for state in (updates._said, updates._downloaded):
            state.clear()
        self.enterContext(mock.patch.object(updates, "newest", side_effect=lambda mc: self.OFFER if mc == "26.2" else None))
        self.said = []
        self.enterContext(mock.patch.object(updates.logger, "info", side_effect=self.said.append))

    def test_a_server_is_told_once_to_download_a_newer_mod(self):
        check = lambda version, on=True: updates.check("friend", version, on)
        for current in ("0.6.0+26.2", "0.10.0+26.2", "0.5.0+26.4"):  # up to date, ahead, or no jar for its Minecraft
            self.assertIsNone(check(current))
        self.assertEqual(check("0.5.9+26.2"), {"type": "update", **self.OFFER})
        self.assertIsNone(check("0.5.9+26.2"))  # already told
        updates.downloaded("friend", "0.6.0")
        with mock.patch.object(updates.time, "monotonic", return_value=time.monotonic() + 2 * updates.OFFER_AGAIN):
            self.assertIsNone(check("0.5.9+26.2"))  # it has it, and is waiting for a restart
        self.assertIsNone(check("0.6.0+26.2"))  # restarted on the new one
        self.assertEqual(updates.available("0.5.9+26.2"), "0.6.0")
        self.assertIsNone(updates.available("0.6.0+26.2"))

    def test_a_failed_download_is_offered_again_later(self):
        self.assertTrue(updates.check("friend", "0.5.9+26.2", True))
        with mock.patch.object(updates.time, "monotonic", return_value=time.monotonic() + 2 * updates.OFFER_AGAIN):
            self.assertTrue(updates.check("friend", "0.5.9+26.2", True))

    def test_a_server_with_updates_off_is_only_mentioned_once(self):
        for _ in range(3):
            self.assertIsNone(updates.check("friend", "0.5.9+26.2", False))
        self.assertEqual(len(self.said), 1)
        self.assertIn("friend is on mod 0.5.9, and 0.6.0 is out", self.said[0])

    def test_reads_the_newest_release_and_hashes_each_jar(self):
        mock.patch.stopall()
        release = {"tag_name": "mod-v0.6.0", "assets": [
            {"name": "tetracubed-core-0.6.0+26.2.jar", "browser_download_url": "https://x/a.jar"},
            {"name": "notes.txt", "browser_download_url": "https://x/notes"}]}
        replies = {updates.RELEASE: mock.Mock(json=lambda: release), "https://x/a.jar": mock.Mock(content=b"jar")}
        with mock.patch.object(updates.requests, "get", side_effect=lambda url, timeout: replies[url]) as get:
            updates._newest.clear()
            updates._fetch()
            updates._fetch()  # the jar isn't downloaded again
        self.assertEqual(updates._newest, {"26.2": {
            "version": "0.6.0", "file": "tetracubed-core-0.6.0+26.2.jar", "url": "https://x/a.jar",
            "sha256": hashlib.sha256(b"jar").hexdigest()}})
        self.assertEqual(get.call_count, 3)
        updates._newest.clear()


class HealthTest(unittest.TestCase):
    def setUp(self):
        mod_link._health.clear()
        self.said = []
        for level in ("info", "warning"):
            self.enterContext(mock.patch.object(mod_link.logger, level, side_effect=self.said.append))

    def reports(self, minutes, **report):
        for second in range(self.now, self.now + minutes * 60, 5):
            mod_link._check_health("creative", mod_link.Report(memory_max_mb=1000, **report), second)
        self.now += minutes * 60

    def test_warns_once_about_lag_that_lasts_and_says_when_it_ends(self):
        self.now = 0
        self.reports(10, tick_ms=80)                     # empty servers don't tick, so this means nothing
        self.reports(2, tick_ms=80, players=["Sam"])     # a blip
        self.reports(1, tick_ms=20, players=["Sam"])
        self.assertEqual(self.said, [])
        self.reports(10, tick_ms=80, players=["Sam"])
        self.assertEqual(len(self.said), 1)
        self.assertIn("creative is lagging: 80 ms", self.said[0])
        self.reports(1, tick_ms=20, players=["Sam"])
        self.assertEqual(self.said[1:], ["creative is running smoothly again"])

    def test_warns_once_when_memory_stays_nearly_full(self):
        self.now = 0
        self.reports(2, memory_used_mb=990)
        self.reports(1, memory_used_mb=500)
        self.reports(10, memory_used_mb=960)
        self.assertEqual(len(self.said), 1)
        self.assertIn("nearly out of memory: 960 of 1000 MB", self.said[0])


class OperationLogTest(unittest.TestCase):
    def test_says_what_happened_to_a_world(self):
        world = World(name="creative")
        mod_link._reports.clear()  # or it waits for a mod another test left connected
        results = {"start": {}, "pause": {"message": "creative paused successfully"},
                   "stop": {"message": "creative isn't running"}}
        said = []
        with mock.patch.object(operations.logger, "info", side_effect=said.append), \
                mock.patch.object(operations.logger, "error", side_effect=said.append), \
                mock.patch.object(operations, "provision", side_effect=lambda action, _: results[action]):
            for action in ("start", "pause", "stop"):
                operations._run(world, operations.Operation(action))
            results["pause"] = {"error": "AWS said no"}
            operations._run(world, operations.Operation("pause"))
        self.assertEqual(said, [
            "⏳ creative is starting", "▶️ creative has started",
            "⏳ creative is pausing", "⏸️ creative is paused, and its world is saved",
            "⏳ creative is stopping", "creative was already off, so there was nothing to stop",
            "⏳ creative is pausing", "creative: pause failed: AWS said no",
        ])


class ApiTest(unittest.TestCase):
    def setUp(self):
        for state in (operations._latest, mod_link._reports, mod_link._commands, mod_link._allowed,
                      mod_link._seen_cache, mod_link._refused):
            state.clear()
        self.enterContext(mock.patch.object(updates, "newest", return_value=None))  # no calls to GitHub
        seen = Path(self.enterContext(tempfile.TemporaryDirectory())) / "new" / "seen.json"
        self.enterContext(mock.patch.object(mod_link, "SEEN_FILE", seen))
        worlds = worlds_from({"tetracubed": {}, "creative": {}, "friend": {"external": True}})
        self.enterContext(mock.patch.object(main, "WORLDS", worlds))
        for state in (watcher._watches, players._answers):
            state.clear()
        self.pulumi = self.enterContext(mock.patch.object(watcher, "ask_pulumi", return_value=watcher.Status("stopped")))
        self.ping = self.enterContext(mock.patch.object(players, "ping", side_effect=TimeoutError("203.0.113.9")))
        self.worlds = worlds
        self.http = TestClient(main.app)
        self.mods = TestClient(main.mod_app)
        self.user = {"Authorization": f"Bearer {main.create_access_token({'sub': 'alex'})}"}

    def report(self, world="creative", token=None, **body):
        token = token or mod_link.mod_token(self.worlds[world])
        return self.mods.post("/mod/report", json=body, headers={"Authorization": f"Bearer {token}"})

    def test_every_world_route_needs_a_login(self):
        for method, path in (
            ("get", "/worlds"), ("get", "/worlds/creative"), ("post", "/worlds/creative/start"),
            ("post", "/worlds/creative/stop"), ("get", "/worlds/creative/mod-code"),
            ("get", "/worlds/creative/backups"), ("post", "/worlds/creative/backups"),
            ("post", "/tetracubed/start"), ("post", "/tetracubed/stop"), ("get", "/tetracubed/resources"),
        ):
            # A mod token must not work as a login either.
            for headers in ({}, {"Authorization": f"Bearer {mod_link.mod_token(self.worlds['friend'])}"}):
                with self.subTest(path):
                    self.assertEqual(getattr(self.http, method)(path, headers=headers).status_code, 401)

    def test_api_responds_during_a_start_and_blocks_conflicts(self):
        release = threading.Event()
        def provision(action, name):
            release.wait(5)
            return {"public_ip": "1.2.3.4"}
        with mock.patch.object(operations, "provision", side_effect=provision) as run:
            bot = {}
            waiting = threading.Thread(target=lambda: bot.update(
                self.http.post("/tetracubed/start", headers=self.user).json()))
            waiting.start()
            time.sleep(0.2)
            state = self.http.get("/worlds/tetracubed", headers=self.user).json()["state"]
            self.assertEqual(state, "starting")
            post = lambda path: self.http.post(path, headers=self.user).status_code
            self.assertEqual(post("/worlds/tetracubed/stop"), 409)
            self.assertEqual(post("/worlds/tetracubed/start"), 202)  # joins, doesn't repeat
            self.assertEqual(post("/worlds/creative/start"), 202)    # other worlds are independent
            self.assertEqual(post("/worlds/friend/start"), 400)
            release.set()
            waiting.join(5)
        self.assertEqual(bot, {"public_ip": "1.2.3.4"})
        self.assertEqual(run.call_count, 2)

    def test_mod_report_makes_a_world_live(self):
        self.assertEqual(self.report("friend", players=["Sam"], max_players=5).json(), {"commands": []})
        world = self.http.get("/worlds/friend", headers=self.user).json()
        self.assertEqual((world["state"], world["live"]["players"]), ("running", ["Sam"]))

    def world(self, name):
        return self.http.get(f"/worlds/{name}", headers=self.user).json()

    def test_players_come_from_the_mod_first_then_minecraft(self):
        self.pulumi.return_value = watcher.Status("running", "1.2.3.4", "play.example")
        self.assertEqual((self.world("creative")["state"], self.world("creative")["players"]), ("running", None))
        players._answers.clear()
        self.ping.side_effect = [players.Players(online=30, max=40, names=["Sam"], version="26.2")]
        seen = self.world("creative")
        self.assertEqual((seen["players"]["online"], seen["players"]["names"], seen["address"]), (30, ["Sam"], "play.example"))
        self.report(players=["Sam", "Al"])
        seen = self.world("creative")["players"]  # and the answer from Minecraft is reused
        self.assertEqual((seen["online"], seen["names"], seen["max"], seen["version"]), (2, ["Sam", "Al"], 40, "26.2"))
        self.assertEqual(self.pulumi.call_count, 1)

    def test_external_server_never_gives_away_its_address(self):
        self.assertEqual(self.world("friend")["state"], "stopped")  # known only through its mod
        self.worlds["friend"].address_env = "FRIEND_SERVER"
        self.assertEqual(self.world("friend")["state"], "unknown")  # meant to have an address, but none is set
        with mock.patch.dict(os.environ, FRIEND_SERVER="203.0.113.9"):
            self.assertEqual(self.world("friend")["state"], "stopped")
            self.assertNotIn("203.0.113", json.dumps(self.world("friend")))
            players._answers.clear()
            self.ping.side_effect = None
            self.ping.return_value = players.Players(online=0, max=20, names=[])
            self.assertEqual(self.world("friend")["state"], "running")
            self.assertNotIn("203.0.113", json.dumps(self.world("friend")))
        self.pulumi.assert_not_called()

    def test_events_are_posted_in_order_as_one_message(self):
        with mock.patch.object(mod_link, "notify") as notify:
            self.report(events=[{"type": "x", "message": m} for m in ("joined", "left")])
        notify.assert_called_once_with("**creative**\njoined\nleft")

    def test_only_mod_routes_are_public(self):
        self.assertTrue(all(route.path.startswith("/mod/") for route in main.mod_app.routes))
        self.assertEqual(self.http.post("/mod/report", json={}).status_code, 404)

    def test_mod_link_is_encrypted_and_recognisable(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            address = f"127.0.0.1:{free.getsockname()[1]}"
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(mod_server, "CERTIFICATE", folder / "new" / "link.pem"))
        self.assertEqual(self.http.get("/worlds/friend/mod-code", headers=self.user).status_code, 409)
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS=address))
        code = self.http.get("/worlds/friend/mod-code", headers=self.user).json()["code"]
        self.assertEqual(code, self.http.get("/worlds/friend/mod-code", headers=self.user).json()["code"])
        self.assertEqual(mod_server.CERTIFICATE.stat().st_mode & 0o777, 0o600)

        with mock.patch.object(mod_server.logger, "info") as said:
            server = mod_server.start(main.mod_app)
        self.addCleanup(setattr, server, "should_exit", True)
        said.assert_called_once_with(f"Mods can connect on port {address.split(':')[1]}")
        for bad in (address, "203.0.113.9", "203.0.113.9:port"):  # in use, no port, not a number
            with mock.patch.dict(os.environ, PUBLIC_ADDRESS=bad), mock.patch.object(mod_server.logger, "error") as said:
                self.assertIsNone(mod_server.start(main.mod_app))
            self.assertIn("Mods can't connect", said.call_args[0][0])
            self.assertNotIn("203.0.113.9", said.call_args[0][0])
        where, fingerprint, token = code.split("/")
        for _ in range(50):
            try:
                pem = ssl.get_server_certificate(tuple(address.split(":")))
                break
            except ConnectionRefusedError:
                time.sleep(0.1)
        self.assertEqual(hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest(), fingerprint)

        def post(path, token=token, **kwargs):
            with warnings.catch_warnings(action="ignore"):
                return requests.post(f"https://{where}{path}", verify=False, timeout=5,
                                     headers={"Authorization": f"Bearer {token}"}, **kwargs).status_code
        self.assertEqual(post("/mod/report", json={"players": ["Sam"]}), 200)
        self.assertEqual(post("/mod/report", token="friend.wrong", json={}), 401)
        self.assertEqual(post("/mod/report", data=b"x" * 8_000_001), 413)
        self.assertEqual(post("/mod/report", data=iter([b"x"])), 413)  # size not given
        self.assertEqual(post("/worlds/creative/start"), 404)
        self.assertEqual(self.world("friend")["players"]["names"], ["Sam"])

    def test_logs_are_for_logged_in_users_and_only_new_lines_are_sent(self):
        self.assertEqual(self.http.get("/logs").status_code, 401)
        self.addCleanup(logs.logger.remove, logs.logger.add(logs._keep, level="INFO"))
        self.report()  # its first connection is logged too, which isn't what this is about
        logs._lines.clear()
        self.report(events=[{"type": "problem", "message": "backup failed: disk full"}])
        first = self.http.get("/logs", headers=self.user).json()
        self.assertEqual([(line["level"], line["text"]) for line in first],
                         [("WARNING", "creative: backup failed: disk full")])
        logs.logger.info("next")
        new = self.http.get("/logs", params={"after": first[-1]["id"]}, headers=self.user).json()
        self.assertEqual([line["text"] for line in new], ["next"])

    def test_backup_schedule_can_be_changed_and_survives_a_restart(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(main.worlds, "CHANGES_FILE", folder / "new" / "changes.json"))
        put = lambda hours: self.http.put("/worlds/friend/backup-hours", json={"hours": hours}, headers=self.user)
        self.assertEqual(self.http.put("/worlds/friend/backup-hours", json={"hours": 6}).status_code, 401)
        for bad in (0, 169, "often"):
            self.assertEqual(put(bad).status_code, 422)
        self.assertEqual(put(6).status_code, 200)
        self.assertEqual(self.world("friend")["backup_hours"], 6)
        again = worlds_from({"friend": {"external": True, "backup_hours": 24}, "other": {}})
        self.assertEqual((again["friend"].backup_hours, again["other"].backup_hours), (6, None))

    def test_a_server_can_be_linked_and_unlinked_while_running(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / "new" / f"{file}.json"))
        self.enterContext(mock.patch.object(mod_server, "mod_code", side_effect=lambda w: mod_link.mod_token(w)))
        link = lambda name: self.http.post("/worlds", json={"name": name}, headers=self.user)
        self.assertEqual(self.http.post("/worlds", json={"name": "sams"}).status_code, 401)
        self.assertEqual(link("sams").status_code, 409)  # mods couldn't connect yet
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        for bad in ("Sams World", "../x", "creative", "x" * 21):
            self.assertEqual(link(bad).status_code, 400)
        token = link("sams").json()["code"]

        self.assertEqual(self.world("sams")["state"], "stopped")
        self.assertEqual(self.report("sams", token=token, players=["Sam"]).status_code, 200)
        self.assertEqual((self.world("sams")["state"], self.world("sams")["players"]["names"]), ("running", ["Sam"]))
        self.assertEqual(self.http.post("/worlds/sams/start", headers=self.user).status_code, 400)
        self.assertIn("sams", worlds_from({"other": {}}))  # survives a restart
        self.http.put("/worlds/sams/backup-hours", json={"hours": 6}, headers=self.user)

        delete = lambda name: self.http.delete(f"/worlds/{name}", headers=self.user).status_code
        self.assertEqual(delete("nope"), 404)
        self.assertEqual(delete("sams"), 200)
        self.assertEqual(self.report("sams", token=token).status_code, 401)
        self.assertNotIn("sams", worlds_from({"other": {}}))
        self.assertNotEqual(link("sams").json()["code"], token)  # a new code each time
        self.assertEqual(self.worlds["sams"].backup_hours, 24)  # backed up unless that's switched off

    def test_settings_can_be_changed_within_their_limits(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(main.worlds, "CHANGES_FILE", folder / "changes.json"))
        put = lambda world, setting, value: self.http.put(
            f"/worlds/{world}/settings", json={"setting": setting, "value": value}, headers=self.user).status_code
        self.assertEqual(self.http.put("/worlds/creative/settings", json={"setting": "pause_minutes", "value": 5}).status_code, 401)
        self.assertEqual(self.world("creative")["settings"], {"pause_minutes": 15, "keep_paused_days": 7})
        self.assertEqual(self.world("friend")["settings"], {"backup_hours": 24})  # on unless switched off
        self.assertEqual(put("friend", "backup_hours", 0), 200)
        self.assertEqual(worlds_from({"friend": {"external": True}})["friend"].backup_hours, 0)  # and off stays off
        self.assertEqual(put("friend", "backup_hours", 24), 200)
        for world, setting, value in (
            ("creative", "pause_minutes", -1), ("creative", "pause_minutes", 1441), ("creative", "cpu", 1),
            ("creative", "backup_hours", 6), ("friend", "pause_minutes", 5), ("friend", "backup_hours", 169),
        ):
            self.assertEqual(put(world, setting, value), 400, (world, setting, value))
        self.assertEqual((put("creative", "pause_minutes", 0), put("friend", "backup_hours", 12)), (200, 200))
        self.assertEqual(self.worlds["creative"].pause_minutes, 0)  # the watcher reads it from here
        self.assertEqual(self.world("friend")["settings"], {"backup_hours": 12})

    def test_whitelist_changes_are_run_by_the_mod(self):
        change = lambda **body: self.http.post("/worlds/creative/whitelist", json=body, headers=self.user)
        self.assertEqual(self.http.post("/worlds/creative/whitelist", json={"action": "list"}).status_code, 401)
        self.assertEqual(change(action="add", player="Sam").status_code, 409)  # not online
        self.report(modules=["backups"])  # its very first report has no version yet
        refused = change(action="add", player="Sam")
        self.assertEqual((refused.status_code, "hasn't turned this on" in refused.json()["detail"]), (409, True))
        self.report(modules=["backups", "commands"])
        for bad in ({"action": "add"}, {"action": "add", "player": "Sam; stop"}, {"action": "op", "player": "Sam"}):
            self.assertIn(change(**bad).status_code, (400, 422), bad)

        def mod():  # picks up the command with its next report, runs it, and answers
            command = {}
            while not command:
                time.sleep(0.05)
                command = next(iter(self.report().json()["commands"]), {})
            self.assertEqual((command["type"], command["command"]), ("run", "whitelist add Sam"))
            self.report(events=[{"type": "result", "message": f"{command['id']}\nAdded Sam to the whitelist"}])
        answering = threading.Thread(target=mod)
        answering.start()
        with mock.patch.object(mod_link, "notify") as notify:
            reply = change(action="add", player="Sam")
            answering.join(5)
        self.assertEqual((reply.status_code, reply.json()), (200, {"message": "Added Sam to the whitelist"}))
        notify.assert_not_called()  # an answer isn't news for Discord
        with mock.patch.object(mod_link, "ask", side_effect=TimeoutError("creative didn't answer")):
            self.assertEqual(change(action="list").status_code, 504)

    def test_operators_are_changed_by_the_mod_only_where_its_owner_allows(self):
        change = lambda **body: self.http.post("/worlds/creative/ops", json=body, headers=self.user)
        self.assertEqual(self.http.post("/worlds/creative/ops", json={"action": "list"}).status_code, 401)
        self.report(modules=["backups", "commands"])  # the whitelist is allowed, operators are not
        refused = change(action="add", player="Sam")
        self.assertEqual((refused.status_code, '"ops" in the mod' in refused.json()["detail"]), (409, True))
        self.report(modules=["backups", "ops"])
        for bad in ({"action": "add"}, {"action": "add", "player": "Sam; stop"}, {"action": "on"}):
            self.assertIn(change(**bad).status_code, (400, 422), bad)

        def mod(expect, answer):
            def run():
                command = {}
                while not command:
                    time.sleep(0.05)
                    command = next(iter(self.report(modules=["ops"]).json()["commands"]), {})
                self.assertEqual(command["command"], expect)
                self.report(modules=["ops"], events=[{"type": "result", "message": f"{command['id']}\n{answer}"}])
            thread = threading.Thread(target=run)
            thread.start()
            return thread
        for body, sent, said in ((dict(action="add", player="Sam"), "op Sam", "Made Sam a server operator"),
                                 (dict(action="remove", player="Sam"), "deop Sam", "Made Sam no longer a server operator"),
                                 (dict(action="list"), "ops", "Operators: Al")):
            answering = mod(sent, said)
            with mock.patch.object(mod_link, "notify"):
                reply = change(**body)
            answering.join(5)
            self.assertEqual((reply.status_code, reply.json()), (200, {"message": said}))
        answering = mod("op Sam", "This mod doesn't run that command")  # a mod from before 0.5.4
        with mock.patch.object(mod_link, "notify"):
            old = change(action="add", player="Sam")
        answering.join(5)
        self.assertEqual((old.status_code, "0.5.4" in old.json()["detail"]), (409, True))

    def test_a_backup_is_restored_at_the_next_start(self):
        s3 = FakeS3()
        backups._restores.clear()
        backups._grants.clear()
        self.enterContext(mock.patch.object(backups, "_s3", return_value=(s3, "bucket")))
        self.enterContext(mock.patch.object(sharing, "_load", return_value=sharing.Record()))  # not a shared world
        s3.objects["friend/daily-1.json"] = (datetime.now(timezone.utc), json.dumps({"world/level.dat": [sha("a"), 1]}).encode())
        ask = lambda backup, world="friend": self.http.put(
            f"/worlds/{world}/restore", json={"backup": backup}, headers=self.user).status_code
        mod = lambda path: self.mods.post(path, headers={"Authorization": f"Bearer {mod_link.mod_token(self.worlds['friend'])}"})
        self.assertEqual((ask("daily-1.json", "creative"), ask("daily-9.json")), (400, 409))  # hosted here; no such backup
        self.assertEqual(mod("/mod/restore/begin").json(), {"restore": False})
        self.assertEqual(mod("/mod/world/files").status_code, 409)  # nothing it may download

        self.report("friend", mod_version="0.5.0", modules=["backups"])  # its owner hasn't opted in
        self.assertEqual(ask("daily-1.json"), 409)
        self.assertEqual(mod("/mod/restore/begin").json(), {"restore": False})
        self.report("friend", mod_version="0.5.0", modules=["backups", "restore"])
        self.assertEqual(ask("daily-1.json"), 200)
        self.assertEqual(self.world("friend")["restore"], "daily-1.json")
        backups._restores.clear()  # as after this API restarts: the request is in S3
        self.assertEqual(mod("/mod/restore/begin").json(), {"restore": True})
        self.assertEqual(mod("/mod/world/files").json(), {"files": {"world/level.dat": [sha("a"), 1]}})
        self.assertEqual(mod("/mod/restore/done").json(), {})
        self.assertEqual(mod("/mod/restore/begin").json(), {"restore": False})  # only once
        self.assertEqual((ask("daily-1.json"), ask(None)), (200, 200))
        self.assertIsNone(self.world("friend")["restore"])

    def test_remembers_when_a_mod_connected_and_says_when_one_is_refused(self):
        said = []
        with mock.patch.object(mod_link.logger, "info", side_effect=said.append), \
                mock.patch.object(mod_link.logger, "warning", side_effect=said.append):
            self.assertIsNone(self.world("friend")["connected"])
            for _ in range(3):
                self.report("friend", token="friend.old-code")
                self.report("friend", token="who.knows")
            self.assertIsNone(self.world("friend")["connected"])
            self.report("friend")
            self.report("friend")
        self.assertEqual(said, [
            "A mod tried to connect as friend and was refused. Its code is out of date: send its owner a new one",
            "A mod tried to connect with an unknown code and was refused",
            "🔗 friend's mod connected for the first time",
        ])
        first = self.world("friend")["connected"]
        self.assertAlmostEqual(first["last"], time.time(), delta=5)
        mod_link._seen_cache.clear()  # as after this API restarts
        mod_link._reports.clear()
        self.assertEqual(self.world("friend")["connected"], first)

    def test_only_servers_hosted_elsewhere_are_sent_updates(self):
        offer = UpdatesTest.OFFER
        updates._said.clear()
        with mock.patch.object(updates, "newest", return_value=offer):
            hosted = self.report("creative", mod_version="0.5.0+26.2", modules=["updates"]).json()["commands"]
            elsewhere = self.report("friend", mod_version="0.5.0+26.2", modules=["updates"]).json()["commands"]
            self.assertEqual((hosted, elsewhere), ([], [{"type": "update", **offer}]))
            self.assertEqual(self.world("friend")["mod"], {"version": "0.5.0+26.2", "newer": "0.6.0"})
            with mock.patch.object(mod_link, "notify") as notify:
                self.report("friend", mod_version="0.5.0+26.2", modules=["updates"], events=[{"type": "updated", "message": "0.6.0"}])
            notify.assert_not_called()
        self.assertEqual(updates._downloaded.get("friend"), "0.6.0")

    def test_a_world_on_aws_can_be_added_started_and_removed(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / f"{file}.json"))
        self.enterContext(mock.patch.object(usage, "FILE", folder / "usage.json"))
        add = lambda **body: self.http.post("/worlds", json={"hosted": True, **body}, headers=self.user)
        for bad in ({"name": "build"}, {"name": "build", "size": "huge"}, {"name": "creative", "size": "small"},
                    {"name": "build", "size": "small", "minecraft_version": "latest; rm"}):
            self.assertEqual(add(**bad).status_code, 400, bad)
        added = add(name="build", size="small", minecraft_version="26.2")  # works without PUBLIC_ADDRESS
        self.assertEqual((added.status_code, added.json()["hosted"]), (201, True))
        self.assertAlmostEqual(added.json()["an_hour"], usage.VCPU_HOUR + 4 * usage.GB_HOUR + usage.IPV4_HOUR, places=3)
        world = self.worlds["build"]
        self.assertEqual((world.external, world.cpu, world.memory, world.minecraft_version, world.s3_prefix),
                         (False, 1024, 4096, "26.2", "/worlds/build/"))
        again = worlds_from({"other": {}})["build"]  # as provision.py and a restarted API see it
        self.assertEqual((again.external, again.cpu, again.stack_name), (False, 1024, "world-build"))

        with mock.patch.object(operations, "provision", return_value={}) as run:
            self.assertEqual(self.http.post("/worlds/build/start", headers=self.user).status_code, 202)
            operations.latest("build").done.wait(5)
        run.assert_called_once_with("start", "build")
        delete = lambda: self.http.delete("/worlds/build", headers=self.user)
        for state in ("running", "paused", "unknown"):
            watcher._watches.clear()
            self.pulumi.return_value = watcher.Status(state, "1.2.3.4" if state == "running" else None)
            self.assertEqual(delete().status_code, 409, state)
        watcher._watches.clear()
        self.pulumi.return_value = watcher.Status("stopped")
        operations._latest.clear()
        self.assertEqual(delete().status_code, 200)
        self.assertNotIn("build", worlds_from({"other": {}}))
        for number in range(main.worlds.MAX_HOSTED):
            self.assertEqual(add(name=f"w{number}", size="small").status_code, 201)
        self.assertEqual(add(name="one-too-many", size="small").status_code, 400)

    def test_worlds_from_the_file_can_be_removed_and_put_back(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE", "REMOVED_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / f"{file}.json"))
        listed = {"tetracubed": {"s3_prefix": "/"}, "creative": {"cpu": 2048, "memory": 8192},
                  "friend": {"external": True}, "friend-ecs": {"shares": "friend"}}
        path = folder / "worlds.json"
        path.write_text(json.dumps(listed))
        self.enterContext(mock.patch.object(main.worlds, "WORLDS_FILE", path))
        self.worlds.clear()
        self.worlds.update(load_worlds(path))
        delete = lambda name: self.http.delete(f"/worlds/{name}", headers=self.user)
        self.assertEqual(self.world("creative")["removable"], True)
        self.assertEqual(self.world("tetracubed")["removable"], False)
        self.assertEqual(delete("tetracubed").status_code, 400)             # the main world stays
        self.assertIn("friend-ecs runs this world", delete("friend").json()["detail"])
        watcher._watches.clear()
        self.pulumi.return_value = watcher.Status("running", "1.2.3.4")
        self.assertEqual(delete("creative").status_code, 409)                # still on AWS
        watcher._watches.clear()
        self.pulumi.return_value = watcher.Status("stopped")
        self.assertEqual([delete(name).status_code for name in ("creative", "friend-ecs", "friend")], [200, 200, 200])
        self.assertEqual(set(load_worlds(path)), {"tetracubed"})             # and after a restart
        self.assertEqual(self.http.get("/worlds/creative", headers=self.user).status_code, 404)

        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        self.enterContext(mock.patch.object(mod_server, "mod_code", return_value="code"))
        back = self.http.post("/worlds", json={"name": "creative", "hosted": True, "size": "small"}, headers=self.user)
        self.assertEqual(back.status_code, 201)
        self.assertEqual((self.worlds["creative"].cpu, self.worlds["creative"].linked), (2048, False))  # as the file has it
        self.assertEqual(self.http.post("/worlds", json={"name": "friend"}, headers=self.user).status_code, 201)
        self.assertEqual(set(load_worlds(path)), {"tetracubed", "creative", "friend"})

    def test_a_world_on_aws_can_be_added_to_run_a_self_hosted_servers_world(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE", "REMOVED_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / f"{file}.json"))
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        self.enterContext(mock.patch.object(mod_server, "mod_code", return_value="code"))
        add = lambda **body: self.http.post("/worlds", json=body, headers=self.user)
        self.assertEqual(add(name="sams").status_code, 201)
        for bad in (dict(name="a", shares="sams"),                                   # not on AWS
                    dict(name="a", hosted=True, size="small", shares="creative"),    # not hosted elsewhere
                    dict(name="a", hosted=True, size="small", shares="nope")):
            self.assertEqual(add(**bad).status_code, 400, bad)
        made = add(name="sams-ecs", hosted=True, size="small", minecraft_version="26.2", shares="sams")
        self.assertEqual((made.status_code, made.json()["shares"]), (201, "sams"))
        self.assertIn("already runs", add(name="sams-two", hosted=True, size="small", shares="sams").json()["detail"])
        self.assertEqual((self.world("sams-ecs")["shares"], self.world("sams")["shared_by"]), ("sams", "sams-ecs"))
        self.assertEqual(backups.folder(self.worlds["sams-ecs"]), "sams")           # they keep their files together
        again = load_worlds(main.worlds.WORLDS_FILE)                                # and after a restart
        self.assertEqual((again["sams-ecs"].shares, again["sams-ecs"].external), ("sams", False))
        self.assertIn("sams-ecs runs this world", self.http.delete("/worlds/sams", headers=self.user).json()["detail"])

    def test_a_new_world_can_be_given_a_seed_a_version_and_no_mods(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE", "REMOVED_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / f"{file}.json"))
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        self.enterContext(mock.patch.object(mod_server, "mod_code", return_value="code"))
        add = lambda **body: self.http.post("/worlds", json=body, headers=self.user)
        self.enterContext(mock.patch.object(main.worlds, "MAX_HOSTED", 20))
        made = add(name="seedy", hosted=True, size="small", minecraft_version="26.4.1", seed="-4172144997902289642", mods=[])
        self.assertEqual((made.status_code, made.json()["seed"], made.json()["minecraft_version"]), (201, "-4172144997902289642", "26.4.1"))
        again = load_worlds(main.worlds.WORLDS_FILE)["seedy"]                # and after a restart
        self.assertEqual((again.seed, again.minecraft_version, again.modrinth_projects, again.startup_commands),
                         ("-4172144997902289642", "26.4.1", [], []))
        usual = add(name="usual", hosted=True, size="small").json()
        self.assertEqual((usual["seed"], self.worlds["usual"].modrinth_projects), (None, None))  # the usual settings apply
        self.assertEqual(add(name="words", hosted=True, size="small", seed="tetra cubed!").status_code, 201)
        self.assertEqual(add(name="bad", hosted=True, size="small", seed="a\nb").status_code, 400)
        # Its own mods, checked with Modrinth first so a start doesn't fail minutes in
        def modrinth(url, params, **_):
            known = {"lithium": [{"id": "v"}], "oldmod": []}
            project = url.split("/")[-2]
            return mock.Mock(status_code=200 if project in known else 404, ok=project in known, json=lambda: known[project])
        with mock.patch.object(mods.requests, "get", modrinth):
            chosen = add(name="modded", hosted=True, size="small", minecraft_version="26.4.1", mods=["lithium", "lithium"])
            self.assertEqual((chosen.status_code, chosen.json()["mods"]), (201, ["lithium"]))
            self.assertEqual(self.worlds["modded"].startup_commands, [])       # not the main world's game rules either
            self.assertEqual(self.world("modded")["setup"], {"minecraft_version": "26.4.1", "seed": None, "mods": ["lithium"]})
            self.assertIn("no mod called nope", add(name="a", hosted=True, size="small", mods=["nope"]).json()["detail"])
            self.assertIn("no Fabric version for Minecraft 26.4.1",
                          add(name="a", hosted=True, size="small", minecraft_version="26.4.1", mods=["oldmod:1.0"]).json()["detail"])
            self.assertEqual(add(name="a", hosted=True, size="small", mods=["bad name; rm"]).status_code, 400)
        with mock.patch.object(mods.requests, "get", side_effect=mods.requests.ConnectionError):
            self.assertEqual(add(name="offline", hosted=True, size="small", mods=["lithium"]).status_code, 201)
        self.assertEqual(add(name="sams").status_code, 201)
        self.assertIn("already exists", add(name="sams-ecs", hosted=True, size="small", shares="sams", seed="1").json()["detail"])

    def test_the_hub_offers_our_worlds_and_only_trusted_players_may_start_one(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in ("LINKED_FILE", "CHANGES_FILE", "REMOVED_FILE"):
            self.enterContext(mock.patch.object(main.worlds, file, folder / f"{file}.json"))
        self.enterContext(mock.patch.dict(os.environ, PUBLIC_ADDRESS="1.2.3.4:8443"))
        self.enterContext(mock.patch.object(mod_server, "mod_code", return_value="code"))
        add = lambda **body: self.http.post("/worlds", json=body, headers=self.user)
        made = add(name="hub", hub=True)
        self.assertEqual((made.status_code, made.json()["hub"]), (201, True))
        hub = self.worlds["hub"]
        self.assertEqual((hub.external, hub.cpu, hub.memory, hub.modrinth_projects), (False, 1024, 2048, []))
        self.assertIn("already the hub", add(name="hub-two", hub=True).json()["detail"])
        self.assertEqual(load_worlds(main.worlds.WORLDS_FILE)["hub"].hub, True)   # and after a restart

        token = mod_link.mod_token(hub)
        ask = lambda path, body=None, world=None: self.mods.post(
            path, json=body or {}, headers={"Authorization": f"Bearer {mod_link.mod_token(world) if world else token}"})
        self.assertEqual(ask("/mod/hub/worlds", world=self.worlds["creative"]).status_code, 403)   # only the hub may ask
        self.assertEqual(ask("/mod/hub/start", {"world": "creative", "player": "Sam", "trusted": True},
                             world=self.worlds["creative"]).status_code, 403)

        # One world is on with someone playing, the other is off
        self.pulumi.side_effect = lambda world: (
            watcher.Status("running", "5.6.7.8") if world.name == "tetracubed" else watcher.Status("stopped"))
        watcher._watches.clear()
        playing = {"online": 2, "max": 20, "names": ["Al", "Bo"], "version": "26.2", "motd": ""}
        with mock.patch.object(main.players, "current", lambda world, address: playing if world.name == "tetracubed" else None):
            offered = {world["name"]: world for world in ask("/mod/hub/worlds").json()["worlds"]}
            self.assertEqual(offered["tetracubed"], {"name": "tetracubed", "about": "2 playing", "ready": True, "address": "5.6.7.8"})
            self.assertEqual(offered["creative"], {"name": "creative", "about": "off", "ready": False, "address": None})
            self.assertNotIn("friend", offered)      # a self-hosted server's address is never given out
            self.assertNotIn("hub", offered)

            start = lambda **body: ask("/mod/hub/start", body).json()["message"]
            with mock.patch.object(main.operations, "submit") as submitted:
                self.assertIn("Ask someone on the hub's whitelist", start(world="creative", player="Guest"))
                submitted.assert_not_called()                    # a start costs money
                self.assertIn("Starting creative", start(world="creative", player="Sam", trusted=True))
                submitted.assert_called_once_with(self.worlds["creative"], "start")
                self.assertIn("no world called", start(world="friend", player="Sam", trusted=True))
                self.assertIn("no world called", start(world="hub", player="Sam", trusted=True))

        # Every other world's mod is told where the hub is, once it's on and answering
        self.assertIsNone(self.report().json()["hub"])
        self.pulumi.side_effect = lambda world: (
            watcher.Status("running", "9.9.9.9") if world.name == "hub" else watcher.Status("stopped"))
        watcher._watches.clear()
        self.report("hub", token=token)
        self.assertEqual(self.report().json()["hub"], "9.9.9.9")
        self.assertNotIn("hub", self.report("hub", token=token).json())          # the hub needs no way back to itself
        self.pulumi.side_effect = None

    def test_mod_tokens_are_per_world_and_revocable(self):
        good = mod_link.mod_token(self.worlds["creative"])
        self.assertEqual(self.report(token=good.replace("creative", "friend")).status_code, 401)
        self.assertEqual(self.report(token="nonsense").status_code, 401)
        self.worlds["creative"].token_version = 2
        self.assertEqual(self.report(token=good).status_code, 401)

    def test_auto_stop_is_off_by_default_and_needs_the_full_idle_time(self):
        with mock.patch.object(operations, "provision", return_value={}):
            self.report(idle_seconds=99999)
            self.assertIsNone(operations.latest("creative"))
            self.worlds["creative"].auto_stop_minutes = 20
            self.report(idle_seconds=1199)
            self.assertIsNone(operations.latest("creative"))
            self.report(idle_seconds=1200)
            self.assertEqual(operations.latest("creative").action, "stop")
            failed = operations.latest("creative")
            self.report(events=[{"type": "ready_to_stop"}], idle_seconds=1210)
            self.assertTrue(failed.done.wait(2))
            self.report(idle_seconds=1220)
            self.assertIs(operations.latest("creative"), failed)

    def test_stop_waits_for_the_mod_to_save(self):
        self.report()
        with mock.patch.object(operations, "provision", return_value={}) as run:
            self.http.post("/worlds/creative/stop", headers=self.user)
            time.sleep(0.1)
            self.assertEqual(self.report().json()["commands"], [{"type": "prepare_stop", "seconds": 30}])
            run.assert_not_called()
            self.report(events=[{"type": "ready_to_stop"}])
            self.assertTrue(operations.latest("creative").done.wait(2))
            run.assert_called_once_with("stop", "creative")


if __name__ == "__main__":
    unittest.main()
