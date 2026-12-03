"""Prove the installed wheel can serve a fresh workspace without a provider."""

from pathlib import Path
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.request import Request, urlopen


@contextmanager
def local_model():
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            incoming = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/responses" and incoming["model"] == "fixture"
            if any(tool.get("name") == "connection_check" for tool in incoming.get("tools", ())):
                output = [{"type": "function_call", "call_id": "call_check",
                           "name": "connection_check", "arguments": "{}"}]
            elif any(item.get("type") == "function_call_output" for item in incoming["input"]):
                output = [{"type": "message", "content": [{"type": "output_text",
                           "text": "Open index.html to see the note index."}]}]
            else:
                output = [{"type": "function_call", "call_id": "call_write",
                           "name": "write", "arguments": json.dumps({"file": "index.html",
                           "text": "<title>Note index</title><h1>Note index</h1>"})}]
            event = {"type": "response.completed", "response": {"output": output}}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            worker.join()


def post(address, path, body):
    request = Request(address + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def main():
    wheel = Path(sys.argv[1]).resolve()
    env = {key: value for key, value in os.environ.items() if not key.startswith("PRAXIS2_")}
    with (tempfile.TemporaryDirectory(prefix="praxis2 smoke ", dir=wheel.parent) as directory,
          local_model() as endpoint):
        root = Path(directory)
        env["XDG_CONFIG_HOME"] = str(root / "config")
        if len(sys.argv) == 3:
            launcher = Path(sys.argv[2]).resolve()
            launch_command = [str(launcher)]
            if launcher.name == "python.exe":
                launch_command += ["-m", "praxis2"]
        else:
            subprocess.run(["uv", "venv", "--python", sys.executable, str(root / "venv")], check=True, env=env)
            os_bin, binary = ("Scripts", "praxis2.exe") if os.name == "nt" else ("bin", "praxis2")
            executable = root / "venv" / os_bin / binary
            interpreter = executable.with_name("python.exe" if os.name == "nt" else "python")
            subprocess.run(["uv", "pip", "install", "--python", str(interpreter), str(wheel)], check=True, env=env)
            launch_command = [str(executable)]
        workspace = root / "project with spaces"
        workspace.mkdir()

        for launch in range(2):
            process = subprocess.Popen(
                [*launch_command, "--port", "0", "serve", "--turns", "--root", str(workspace)],
                cwd=workspace, stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            )
            try:
                assert process.stdout is not None
                line = process.stdout.readline()
                assert line.startswith("Praxis2: "), f"Unexpected startup line: {line!r}"
                address = line.split()[1]
                with urlopen(address, timeout=10) as response:
                    assert b"<title>Praxis2</title>" in response.read()
                with urlopen(address + "app.js", timeout=10) as response:
                    assert response.read()
                settings = address + "api/settings"
                if launch == 0:
                    entry = {
                        "id": "fixture1", "type": "custom", "label": "Fixture", "enabled": True,
                        "base_url": endpoint, "protocol": "responses", "model": "fixture",
                        "token": "test-key-not-a-credential",
                    }
                    config = {"entries": [entry]}
                    assert post(address, "api/test-connection", {"entry": entry})["ok"]
                    assert post(address, "api/settings", config)["entries"][0]["has_token"]
                else:
                    with urlopen(settings, timeout=10) as response:
                        config = json.load(response)
                    saved = config["entries"][0]
                    assert saved["model"] == "fixture" and saved["has_token"]
                    assert "token" not in saved
                    post(address, "api/input", {"content": "Create a small HTML note index."})
                    with urlopen(address + "api/wait?view=summary&seconds=15", timeout=20) as response:
                        assert json.load(response)["idle"]
                    assert "<h1>Note index</h1>" in (workspace / "index.html").read_text()
                subprocess.run(
                    [*launch_command, "--port", address.split(":")[2].strip("/"), "stop", "--root", str(workspace)],
                    check=True, env=env, timeout=15,
                )
                assert process.wait(timeout=15) == 0
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    main()
