"""Boot a real Minecraft server with the built mod and a stand-in API, and check
that it reports in, backs up and stops safely. Run through build.sh --test.

Covers everything that touches Minecraft except player events (joins, deaths...).
"""
import glob
import http.server
import io
import json
import os
import shutil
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
LOADER = next(line.split("=")[1].strip() for line in open(HERE / "gradle.properties") if line.startswith("loader_version"))

seen = {}            # what the mod has done so far
commands = []        # what to tell it next
backup = io.BytesIO()


class StandInApi(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = {}
        if self.path == "/mod/report":
            if "memory_max_mb" in body:
                seen["status"] = body
            for event in body["events"]:
                seen[event["type"]] = event["message"]
            reply = {"commands": commands[:]}
            commands.clear()
        elif self.path == "/mod/backup/begin":
            reply = {"part_size": 1 << 20}
        elif self.path == "/mod/backup/part":
            reply = {"url": f"http://127.0.0.1:{self.server.server_port}/upload"}
        elif self.path == "/mod/backup/finish":
            seen["backup"] = True
        self.answer(json.dumps(reply).encode())

    def do_PUT(self):
        backup.write(self.rfile.read(int(self.headers["Content-Length"])))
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


def java_for(version):
    major = 21 if version.startswith("1.") else 25
    homes = [os.getenv(f"JAVA_HOME_{major}_X64"), *glob.glob(f"/usr/lib/jvm/java-{major}-openjdk*")]
    return next((f"{home}/bin/java" for home in homes if home), "java")


def main():
    api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandInApi)
    threading.Thread(target=api.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "mods").mkdir()
        (folder / ".fabric/server").mkdir(parents=True)
        shutil.copy(next((HERE / "build/libs").glob(f"*+{VERSION}.jar")), folder / "mods")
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
                [java_for(VERSION), "-Xmx1500M", "-jar", "server.jar", "nogui"], cwd=folder, stdout=log,
                stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True,
                env={**os.environ, "TETRACUBED_API_URL": f"http://127.0.0.1:{api.server_port}", "TETRACUBED_TOKEN": "test"})

        def wait_for(name, seconds):
            deadline = time.monotonic() + seconds
            while name not in seen:
                if server.poll() is not None or time.monotonic() > deadline or "backup_failed" in seen:
                    raise AssertionError(f"never got '{name}' {seen.get('backup_failed', '')}")
                time.sleep(0.2)
            print(f"  ok: {name}")

        try:
            wait_for("ready", 180)
            wait_for("status", 20)
            time.sleep(4)  # let it pause
            commands.append({"type": "backup", "upload_mbps": 1000})
            wait_for("backup", 60)
            files = zipfile.ZipFile(backup).namelist()
            assert "world/level.dat" in files and any(f.endswith(".mca") for f in files), files
            assert "world/session.lock" not in files
            commands.append({"type": "prepare_stop", "seconds": 1})
            wait_for("ready_to_stop", 30)
            server.stdin.write("stop\n")
            server.stdin.flush()
            assert server.wait(60) == 0, "the server didn't stop cleanly"
        except Exception:
            print((folder / "log.txt").read_text()[-6000:])
            raise
        finally:
            server.kill()
            server.wait()
    print(f"Minecraft {VERSION}: works")


main()
