"""Boot a real Minecraft server with the built mod and a stand-in API, and check
that it reports in, backs up and stops safely. Run through build.sh --test.

Covers everything that touches Minecraft except player events (joins, deaths...).
"""
import base64
import hashlib
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

VERSION, FABRIC_API = sys.argv[1:]
HERE = Path(__file__).parent
MOD_VERSION = next(line.split("=")[1].strip() for line in open(HERE / "gradle.properties") if line.startswith("mod_version"))
LOADER = next(line.split("=")[1].strip() for line in open(HERE / "gradle.properties") if line.startswith("loader_version"))

# What this server's owner has allowed. Set SMOKE_ENABLE=commands to check that operators stay off.
ENABLE = os.environ.get("SMOKE_ENABLE", "commands,ops")
seen = {}            # what the mod has done so far
commands = []        # what to tell it next
answers = {}    # id -> what the server said when the mod ran a command for us
listed = {}     # path -> [sha256, size], as the mod described its world
uploaded = {}   # sha256 -> size
storage_port = None
NEWER_JAR = None


class StandInApi(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = {}
        if self.path == "/mod/report" and seen.get("offline"):
            self.send_response(503)  # as if the API had gone away
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/mod/report":
            if "memory_max_mb" in body:
                seen["status"] = body
            if "mods" in body:
                seen.setdefault("mod lists", []).append(body["mods"])
            for event in body["events"]:
                seen[event["type"]] = event["message"]
                if event["type"] == "result":
                    answers.update([event["message"].split("\n", 1)])
            reply = {"commands": commands[:], "hub": "hub.example.net"}
            commands.clear()
        elif self.path == "/mod/backup/begin" and uploaded and "dropped" not in seen:
            seen["dropped"] = True  # a lost connection: the mod should try once more
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        elif self.path == "/mod/backup/begin":
            listed.update(body["files"])
            if not uploaded:   # the first backup: everything is new
                reply = {"upload": sorted({sha for sha, _ in body["files"].values()})}
            else:              # the second: only what has changed
                reply = {"upload": sorted({sha for sha, _ in body["files"].values()} - uploaded.keys())}
                seen["changed"] = reply["upload"]
        elif self.path == "/mod/restore/begin":
            reply = {"restore": False}
        elif self.path == "/mod/backup/links":
            reply = {"links": {sha: f"http://127.0.0.1:{storage_port}/{sha}" for sha in body["hashes"]}}
        elif self.path == "/mod/backup/finish":
            seen["second backup" if "backup" in seen else "backup"] = True
        self.answer(json.dumps(reply).encode())

    def do_GET(self):  # a newer version of the mod, as GitHub would serve it
        self.answer(NEWER_JAR.read_bytes() if self.path == f"/{NEWER_JAR.name}" else b"")

    def do_PUT(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        sha = hashlib.sha256(data).hexdigest()
        # What S3 checks: the contents match the name and the checksum sent with them.
        assert self.path == f"/{sha}" and base64.b64decode(self.headers["x-amz-checksum-sha256"]).hex() == sha
        uploaded[sha] = len(data)
        self.answer(b"")

    def answer(self, data):
        self.send_response(200)
        self.send_header("ETag", '"x"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def download(url, path):
    with urllib.request.urlopen(url, timeout=60) as response, open(path, "wb") as file:
        shutil.copyfileobj(response, file)


def get_json(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def serve(certificate=None):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandInApi)
    if certificate:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


def main():
    global storage_port
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        pem = folder / "api.pem"
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test",
                               "-keyout", "-", "-out", "-"], check=True, capture_output=True, text=True).stdout
        pem.write_text(made)
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(made[made.index("-----BEGIN CERTIFICATE"):])).hexdigest()
        storage_port = serve()
        code = f"127.0.0.1:{serve(pem)}/{fingerprint}/test"

        (folder / "mods").mkdir()
        (folder / ".fabric/server").mkdir(parents=True)
        built = max((HERE / "build/libs").glob(f"*+{VERSION}.jar"), key=os.path.getmtime)
        shutil.copy(built, folder / "mods")
        # An older copy, as an earlier update would leave behind. It should be tidied away.
        older = folder / "mods" / f"tetracubed-core-0.0.1+{VERSION}.jar"
        with zipfile.ZipFile(older, "w") as empty:
            empty.writestr("left-behind.txt", "")
        global NEWER_JAR
        NEWER_JAR = folder / f"tetracubed-core-99.0.0+{VERSION}.jar"
        shutil.copy(built, NEWER_JAR)
        download("https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/"
                 + urllib.parse.quote(f"{FABRIC_API}/fabric-api-{FABRIC_API}.jar"), folder / "mods/fabric-api.jar")
        installer = next(i["version"] for i in get_json("https://meta.fabricmc.net/v2/versions/installer") if i["stable"])
        download(f"https://meta.fabricmc.net/v2/versions/loader/{VERSION}/{LOADER}/{installer}/server/jar", folder / "server.jar")
        manifest = get_json("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
        details = get_json(next(v["url"] for v in manifest["versions"] if v["id"] == VERSION))
        download(details["downloads"]["server"]["url"], folder / f".fabric/server/{VERSION}-server.jar")

        (folder / "eula.txt").write_text("eula=true\n")
        # Pausing quickly checks that the mod keeps working when Minecraft stops ticking.
        (folder / "server.properties").write_text("server-port=0\nlevel-type=flat\npause-when-empty-seconds=2\n")

        with open(folder / "log.txt", "w") as log:
            server = subprocess.Popen(
                [f"{os.environ['JAVA_HOME']}/bin/java" if "JAVA_HOME" in os.environ else "java", "-Xmx1500M",
                 f"-Dtetracubed.updates.from=http://127.0.0.1:{storage_port}/", "-jar", "server.jar", "nogui"], cwd=folder, stdout=log,
                stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True,
                env={**os.environ, "TETRACUBED_ENABLE": ENABLE})

        def wait_for(name, seconds):
            deadline = time.monotonic() + seconds
            while name not in seen:
                if server.poll() is not None or time.monotonic() > deadline or "problem" in seen:
                    raise AssertionError(f"never got '{name}' {seen.get('problem', '')}")
                time.sleep(0.2)
            print(f"  ok: {name}")

        def console(text):
            return text in (folder / "log.txt").read_text()

        def type_in(command):
            server.stdin.write(command + "\n")
            server.stdin.flush()

        try:
            # It starts with no code, and is linked from the console without a restart.
            for _ in range(900):
                if console("Done (") or server.poll() is not None:
                    break
                time.sleep(0.2)
            assert console("Not linked yet") and not seen, "it should do nothing until it's linked"
            type_in("tetracubed link not-a-code")
            type_in(f"tetracubed link {code}")
            wait_for("ready", 60)  # what happened before it was linked is sent once it is
            type_in("tetracubed status")
            time.sleep(2)
            assert console("That isn't a whole code") and console("Code saved. Connected to the Tetracubed API."), "link command"
            assert json.loads((folder / "config/tetracubed/config.json").read_text())["code"] == code
            print("  ok: linked from the console, without a restart")
            # Moving between worlds is for players, so the console is told so. This also
            # proves the commands registered, which Minecraft 26.4 is strict about.
            for command in ("tetracubed worlds", "tetracubed go sandbox", "tetracubed hub"):
                type_in(command)
            for _ in range(50):
                if (folder / "log.txt").read_text().count("That only works for a player") == 3:
                    break
                time.sleep(0.2)
            assert (folder / "log.txt").read_text().count("That only works for a player") == 3, "the hub commands"
            print("  ok: hub commands are there, and are for players")

            # A newer version is downloaded next to the running one, but only if it's the real thing.
            assert not older.exists(), "the older copy wasn't tidied away"
            update = {"type": "update", "version": "99.0.0", "file": NEWER_JAR.name,
                      "url": f"http://127.0.0.1:{storage_port}/{NEWER_JAR.name}"}
            arrived = folder / "mods" / NEWER_JAR.name
            commands.append({**update, "sha256": "0" * 64})
            commands.append({**update, "url": f"http://127.0.0.1:{storage_port + 1}/{NEWER_JAR.name}"})
            for _ in range(100):
                if "problem" in seen:
                    break
                time.sleep(0.2)
            time.sleep(1)
            assert "didn't match" in seen.pop("problem", "") or "releases" in seen.get("problem", ""), seen
            seen.pop("problem", None)
            assert not arrived.exists() and not list((folder / "mods").glob("*.part")), "a bad download was kept"
            commands.append({**update, "sha256": hashlib.sha256(NEWER_JAR.read_bytes()).hexdigest()})
            wait_for("updated", 30)
            assert arrived.read_bytes() == NEWER_JAR.read_bytes() and seen["updated"] == "99.0.0"
            print("  ok: refused two bad updates, then downloaded a good one")
            wait_for("status", 20)
            time.sleep(4)  # let it pause
            (folder / "world/empty.txt").touch()  # worlds can hold empty files
            commands.append({"type": "backup", "upload_mbps": 1000})
            wait_for("backup", 60)
            assert "world/level.dat" in listed and any(f.endswith(".mca") for f in listed), list(listed)
            assert "world/session.lock" not in listed
            assert listed["world/empty.txt"][1] == 0
            assert all(uploaded.get(sha) == size for sha, size in listed.values()), "not every file arrived"
            first = len(uploaded)
            type_in("time set 1000")  # changes level.dat and little else
            time.sleep(1)
            # This time it's asked for a mod too, as it would be for one found nowhere else
            commands.append({"type": "backup", "upload_mbps": 1000,
                             "jars": ["fabric-api.jar", "../server.jar", "missing.jar", "../server.properties"]})
            wait_for("second backup", 60)
            jar = folder / "mods/fabric-api.jar"
            assert [path for path in listed if not path.startswith("world/") and "/" in path] == ["mods/fabric-api.jar"], \
                [path for path in listed if not path.startswith("world/")]
            assert listed["mods/fabric-api.jar"] == [hashlib.sha256(jar.read_bytes()).hexdigest(), jar.stat().st_size]
            assert uploaded[listed["mods/fabric-api.jar"][0]] == jar.stat().st_size
            # It said what mods it has, once: those in the mods folder, not the ones packed inside them
            assert len(seen["mod lists"]) == 1, len(seen["mod lists"])
            told = {mod["id"]: mod for mod in seen["mod lists"][0]}
            assert set(told) == {"fabric-api", "tetracubed-core"}, sorted(told)
            assert told["fabric-api"]["file"] == "fabric-api.jar" and told["fabric-api"]["version"] == FABRIC_API, told["fabric-api"]
            assert told["fabric-api"]["sha1"] == hashlib.sha1(jar.read_bytes()).hexdigest()
            print(f"  ok: listed its mods ({', '.join(mod['name'] + ' ' + mod['version'] for mod in told.values())}), and backed up the one asked for")
            assert 0 < len(seen["changed"]) < first / 2, f"{len(seen['changed'])} of {first} files were sent again"
            assert "dropped" in seen
            print(f"  ok: second backup survived a dropped connection, and sent {len(seen['changed'])} of {first} files")
            commands.append({"type": "run", "id": "a", "command": "whitelist list"})
            commands.append({"type": "run", "id": "b", "command": "op Notch"})
            commands.append({"type": "run", "id": "c", "command": "ops"})
            commands.append({"type": "run", "id": "d", "command": "stop"})
            wait_for("result", 30)
            for _ in range(300):  # each answer is sent as soon as its command has run
                if len(answers) == 4:
                    break
                time.sleep(0.2)
            refused = "This mod doesn't run that command"
            assert "whitelist" in answers["a"].lower() and answers["d"] == refused, answers
            print(f"  ok: whitelist command answered: {answers['a']}")
            if "ops" in ENABLE:  # the server ran it, whatever it made of that name
                assert answers["b"] != refused and (answers["c"].startswith("Operators:") or answers["c"] == "There are no operators"), answers
                print(f"  ok: operator commands answered: {answers['b']} / {answers['c']}")
            else:                # operators are a separate thing to allow
                assert answers["b"] == refused and answers["c"] == refused, answers
                print("  ok: refused to change operators, which wasn't switched on")
            assert seen["status"]["mod_version"].startswith(MOD_VERSION), seen["status"]
            # Backups and updates are on unless turned off. Restore and sharing must be asked for; this test asked for commands.
            on = set(seen["status"]["modules"])
            assert {"backups", "updates", "commands"} <= on and not {"restore", "sharing"} & on, on
            assert ("ops" in on) == ("ops" in ENABLE), on
            # The API goes away for over a minute: the console says so once, then once more when it's back
            seen["offline"] = True
            for _ in range(90):
                if console("Disconnected from the Tetracubed API"):
                    break
                time.sleep(1)
            assert console("Disconnected from the Tetracubed API"), "it never said the API had gone"
            seen["offline"] = False
            for _ in range(30):
                if console("Reconnected to the Tetracubed API"):
                    break
                time.sleep(1)
            text = (folder / "logs/latest.log").read_text()
            assert text.count("Disconnected from the Tetracubed API") == 1 and text.count("Reconnected to the Tetracubed API") == 1, "said once each"
            assert server.poll() is None, "the server should carry on"
            print("  ok: said once that the API had gone, and once that it was back")
            commands.append({"type": "prepare_stop", "seconds": 1})
            wait_for("ready_to_stop", 30)
            type_in("stop")
            assert server.wait(60) == 0, "the server didn't stop cleanly"
            assert "stopped" in seen, "it never said it was shutting down"
        except Exception:
            print((folder / "log.txt").read_text()[-6000:])
            raise
        finally:
            server.kill()
            server.wait()
    print(f"Minecraft {VERSION}: works")


main()
