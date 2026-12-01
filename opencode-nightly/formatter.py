"""Run the trusted formatter with candidate text on stdin and no network or credentials."""

import json
import os
from pathlib import Path
import subprocess


UBUNTU = "ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b"
SANDBOX = ["docker", "run", "--rm", "-i", "--pull=never", "--network=none", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--pids-limit=256", "--memory=2g"]


def format_file(runtime, path, text):
    return subprocess.run(
        [*SANDBOX, *runtime, "--stdin-filename", path, "-"],
        input=text, capture_output=True, timeout=90,
    )


def prepare():
    project = Path.cwd()
    elixir, erlang = (Path(subprocess.check_output(["mise", "where", tool], text=True).strip()).resolve()
                      for tool in ("elixir", "erlang"))
    archives = Path(subprocess.check_output(["elixir", "-e", "IO.puts(Mix.path_for(:archives))"],
                                            text=True).strip()).resolve()
    # Keep absolute build paths (compiled dependencies can contain them). Mount libraries from
    # the same Ubuntu runner that built the NIFs. Never mount HOME, the runner temp, or its socket.
    runtime = ["--read-only", "--tmpfs", "/tmp", "--workdir", str(project), "--env", "HOME=/tmp",
               "--env", "MIX_ENV=test", "--env", "LANG=C.UTF-8", "--env", f"MIX_ARCHIVES={archives}",
               "--env", f"PATH={elixir}/bin:{erlang}/bin:/usr/bin:/bin"]
    # Mix checks Git dependency locks while loading formatter plugins, even with --no-compile.
    for source in (project, elixir, erlang, Path("/usr/bin/git"), Path("/usr/lib")):
        runtime.extend(["--mount", f"type=bind,src={source},dst={source},readonly"])
    if not archives.is_relative_to(elixir):
        runtime.extend(["--mount", f"type=bind,src={archives},dst={archives},readonly"])
    runtime.extend(["--tmpfs", f"{project}/.git", UBUNTU, "timeout", "80", "mix", "format", "--no-compile"])
    subprocess.run(["docker", "pull", UBUNTU], check=True)
    sample = b"x=1\n"
    # A project-defined plugin can emit compilation messages on the first run.
    host = ["mix", "format", "--stdin-filename", "lib/example.ex", "-"]
    subprocess.run(host, input=sample, stdout=subprocess.DEVNULL, check=True)
    expected = subprocess.check_output(host, input=sample)
    result = format_file(runtime, "lib/example.ex", sample)
    if result.returncode or result.stdout != expected:
        raise RuntimeError(f"Sandbox formatter disagrees with host Mix: {result.stderr.decode(errors='replace')}")
    (Path(os.environ["RUNNER_TEMP"]) / "nightly-formatter.json").write_text(json.dumps(runtime))


if __name__ == "__main__":
    prepare()
