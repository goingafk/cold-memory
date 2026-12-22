"""Exercise the real Compose image and Debian guest installer with disposable storage."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
BASE = next(line.split()[1] for line in (ROOT / "Dockerfile").read_text().splitlines()
            if line.startswith("FROM "))


def checked(*argv, env=None, error=None, data=None):
    cmd = subprocess.run(argv, cwd=ROOT, env=env, text=True, input=data, capture_output=True, timeout=180)
    if error is not None:
        if cmd.returncode == 0 or error not in cmd.stderr:
            raise AssertionError(f"expected rejection ({error}): {argv}\n{cmd.stderr}\n{cmd.stdout}")
        return cmd.stdout
    if cmd.returncode:
        raise RuntimeError(f"{argv}: exit {cmd.returncode}\n{cmd.stderr}\n{cmd.stdout}")
    return cmd.stdout


def verify_hit(receipt, result):
    assert result["status"] == "ok", result
    match, = result["matches"]
    assert (match["source"], match["version"], match["line"], match["text"]) == (
        "workspace", "2", 2, "Use the new blue zone flag.",
    ), match
    assert match["revision"] == receipt["revision"], match


def docker_smoke():
    with tempfile.TemporaryDirectory(prefix="cold-memory-") as temp:
        env = {**os.environ, "COLD_MEMORY_DATA_DIR": temp,
               "COLD_MEMORY_IMPORT_DIR": str(ROOT / "demo"),
               "COLD_MEMORY_UID": str(os.getuid()), "COLD_MEMORY_GID": str(os.getgid())}
        if os.getuid() == 0:
            os.chown(temp, 10001, 10001)
            env.update(COLD_MEMORY_UID="10001", COLD_MEMORY_GID="10001")
        compose = ("docker", "compose", "-p", "cm-smoke-" + uuid.uuid4().hex[:10])
        config = json.loads(checked(*compose, "config", "--format", "json", env=env))
        service = config["services"]["cold-memory"]
        assert service["network_mode"] == "none" and service["read_only"] is True
        assert service.get("ports", []) == [] and service["volumes"][0]["bind"]["create_host_path"] is False
        checked(*compose, "build", env=env)

        def invoke(*args, **kwargs):
            return checked(*compose, "run", "--rm", "-T", "cold-memory", *args, **kwargs)

        receipt = json.loads(invoke("import", "--source", "workspace", "--version", "2",
                                    "/input/workspace-v2.txt", env=env))
        verify_hit(receipt, json.loads(invoke("recall", "--version", "2", "blue flag", env=env)))
        assert json.loads(invoke("recall", "--version", "1", "blue flag", env=env))["status"] == "insufficient_evidence"
        requests = '{"version":"2","query":"blue flag"}\nnot json\n{"version":"1","query":"blue flag"}\n'
        hit, error, miss = map(json.loads, invoke("serve-stdio", env=env, data=requests).splitlines())
        verify_hit(receipt, hit)
        assert error == {"status": "error", "code": "invalid_request"}
        assert miss == {"status": "insufficient_evidence", "matches": []}
        missing = str(Path(temp) / "absent")
        invoke("recall", "--version", "2", "blue flag", error="bind source path does not exist",
               env={**env, "COLD_MEMORY_DATA_DIR": missing})
        assert not Path(missing).exists()
    print("PASS: Docker Compose build, offline CLI and worker recall across containers, and missing-path rejection")


def guest_smoke():
    docker = ("docker", "run", "--rm", "--network", "none", "--mount",
              f"type=bind,source={ROOT},target=/src,readonly")
    checked(*docker, BASE, "bash", "/src/scripts/install-ct.sh", error="data mount is not mounted")
    checked(*docker, BASE, "bash", "/src/scripts/ct-launch.sh", "--help", error="data mount is not mounted")
    checked(*docker, BASE, "bash", "-ec", "mkdir /etc/pve; bash /src/scripts/install-ct.sh",
            error="refusing to install on a Proxmox host")
    output = checked(
        *docker, "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m", BASE, "bash", "-ec",
        "bash /src/scripts/install-ct.sh >&2; "
        "cold-memory import --source workspace --version 2 /src/demo/workspace-v2.txt; "
        "bash /src/scripts/install-ct.sh >&2; "
        "cold-memory recall --version 2 'blue flag'; "
        "test \"$(stat -c '%U %a' /srv/cold-memory/store/catalog.sqlite3)\" = 'cold-memory 600'",
    )
    receipt, result = map(json.loads, output.splitlines())
    verify_hit(receipt, result)
    print("PASS: Debian guest install and reinstall, non-root catalog, offline recall, host and mount guards")
    untouched = checked(
        *docker, "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m", BASE, "bash", "-ec",
        "install -d /srv/cold-memory/store; "
        "install -m 0600 /dev/null /srv/cold-memory/store/catalog.sqlite3; "
        "if bash /src/scripts/install-ct.sh; then exit 0; fi; "
        "stat -c '%u %a' /srv/cold-memory/store/catalog.sqlite3; exit 1",
        error="service account cannot access the existing catalog",
    )
    assert untouched.strip() == "0 600", untouched
    print("PASS: guest installer rejects an unreadable catalog without changing its ownership")


def guest_deps_smoke():
    output = checked(
        "docker", "run", "--rm", "--mount", f"type=bind,source={ROOT},target=/src,readonly",
        "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m",
        "debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
        "bash", "-ec", 'test -z "$(command -v python3 || true)"; '
        "bash /src/scripts/install-ct.sh --install-deps >&2; "
        "cold-memory import --source workspace --version 2 /src/demo/workspace-v2.txt; "
        "cold-memory recall --version 2 'blue flag'",
    )
    verify_hit(*map(json.loads, output.splitlines()))
    print("PASS: fresh Debian 13 guest installs Python from Debian and recalls evidence")


if __name__ == "__main__":
    suite = sys.argv[1:] or ["docker", "guest", "guest-deps"]
    for name in suite:
        {"docker": docker_smoke, "guest": guest_smoke, "guest-deps": guest_deps_smoke}[name]()
