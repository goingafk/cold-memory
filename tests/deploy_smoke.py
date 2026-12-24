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
    restored = checked(
        *docker, "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=100m", BASE, "bash", "-ec",
        "bash /src/scripts/install-ct.sh >&2; "
        "cold-memory import --source workspace --version 2 /src/demo/workspace-v2.txt; "
        "cold-memory backup >&2; rm /srv/cold-memory/store/catalog.sqlite3*; "
        "cold-memory recall --version 2 'blue flag' | grep -q insufficient_evidence; "
        "cold-memory restore >&2; cold-memory recall --version 2 'blue flag'; "
        "test \"$(stat -c '%U %a' /srv/cold-memory/store/catalog.sqlite3)\" = 'cold-memory 600'",
    )
    verify_hit(*map(json.loads, restored.splitlines()))
    print("PASS: a wiped catalog comes back from its backup")
    print("PASS: Debian guest install and reinstall, non-root catalog, offline recall, host and mount guards")
    upgraded = checked(
        *docker, "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m", BASE, "bash", "-ec",
        "bash /src/scripts/install-ct.sh >&2; "
        "runuser -u cold-memory -- python3 -c \"import sqlite3; "
        "db = sqlite3.connect('/srv/cold-memory/store/catalog.sqlite3'); "
        "db.execute('CREATE VIRTUAL TABLE evidence USING fts5(source UNINDEXED, version UNINDEXED, "
        "revision UNINDEXED, line UNINDEXED, text)'); "
        "db.execute('INSERT INTO evidence VALUES (?, ?, ?, ?, ?)', ('demo', '1', 'a', 4, 'amber flag')); "
        "db.commit()\"; "
        "bash /src/scripts/install-ct.sh >&2; cold-memory recall --version 1 amber",
    )
    assert json.loads(upgraded)["matches"][0]["line"] == 4, upgraded
    print("PASS: reinstalling converts a catalog written by an older version")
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


def ssh_smoke():
    """Log in with an allowed key and check that it reaches the AI tools and nothing else."""
    hello = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    output = checked(
        "docker", "run", "--rm", "--mount", f"type=bind,source={ROOT},target=/src,readonly",
        "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m",
        "debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
        "bash", "-ec",
        "bash /src/scripts/install-ct.sh --install-deps >&2; "
        "if cold-memory-allow-key 'ssh-ed25519 AAAA\ncommand' >&2; then exit 9; fi; "
        "apt-get install -y --no-install-recommends openssh-client >&2; ssh-keygen -q -t ed25519 -N '' -f /tmp/key; "
        "cold-memory-allow-key \"$(cat /tmp/key.pub)\" >&2; cold-memory-allow-key \"$(cat /tmp/key.pub)\" >&2; "
        "test \"$(wc -l </root/.ssh/authorized_keys)\" = 1; /usr/sbin/sshd; "
        "ssh='ssh -i /tmp/key -o BatchMode=yes -o StrictHostKeyChecking=accept-new root@127.0.0.1'; "
        f"echo '{hello}' | $ssh; echo '{hello}' | $ssh 'cat /etc/shadow'",
    )
    replies = [json.loads(line) for line in output.splitlines()]
    assert len(replies) == 2 and all(len(reply["result"]["tools"]) == 4 for reply in replies), output
    print("PASS: an allowed SSH key reaches the AI tools and cannot run other commands")


def proxmox_smoke():
    """Run the host script against fake Proxmox tools; the in-guest installer is the real one."""
    def host(script, pve=True, error=None, data=None, **fake):
        tools = "pct pvesm pvesh pveam curl dpkg sleep ip" + (" pveversion" if pve else "")
        setup = (f"mkdir /fake; for t in {tools}; do ln -s /src/tests/fake_pve.sh /fake/$t; done; "
                 "export PATH=/fake:$PATH FAKE_LOG=/tmp/log; touch $FAKE_LOG; run=/src/scripts/proxmox-create.sh; ")
        env = [part for key, value in fake.items() for part in ("-e", f"{key}={value}")]
        return checked("docker", "run", "--rm", "-i", "--network", "none", *env,
                       "--mount", f"type=bind,source={ROOT},target=/src,readonly",
                       "--tmpfs", "/srv/cold-memory:rw,nosuid,nodev,size=16m",
                       BASE, "bash", "-ec", setup + script, error=error, data=data)

    def rejected(message, args="--yes", **kwargs):
        output = host(f"if bash $run {args} >&2; then exit 0; fi; cat $FAKE_LOG; exit 1", error=message, **kwargs)
        for change in ("pct create", "pct push", "pct start", "pveam download"):
            assert change not in output, output

    # Answers: container ID, pool, data GiB, cores, memory, bridge, address, dashboard, confirm.
    output = host("bash $run >&2; cat $FAKE_LOG; echo ---; ls -A /srv/cold-memory/store; echo ---; "
                  "cold-memory recall --version 2 'blue flag'", data="\ntank\n186\n\n\n\n\n\ny\n")
    log, store, recall = output.split("---\n")
    create, = [line for line in log.splitlines() if line.startswith("pct create")]
    for expected in ("pct create 120 local:vztmpl/debian-13-standard_13.10-1_amd64.tar.zst", "--unprivileged 1",
                     "--rootfs tank:4", "--mp0 tank:186,mp=/srv/cold-memory,backup=1",
                     "--net0 name=eth0,bridge=vmbr1,ip=dhcp"):
        assert expected in create, create
    assert store == "", store
    assert json.loads(recall)["status"] == "insufficient_evidence", recall
    print("PASS: Proxmox script creates the container, runs the real installer and leaves the catalog empty")

    rejected("cancelled", args="", data="\ntank\n\n\n\n\n\n\n\n")
    rejected("cancelled", args="", data="")
    rejected("set CM_STORAGE")
    rejected("not an active container storage", CM_STORAGE="offline")
    rejected("only 80 GiB free", CM_STORAGE="local-lvm", CM_DATA_GIB="77")
    rejected("ID 100 is already in use", CM_STORAGE="tank", CM_CTID="100")
    rejected("invalid data size", CM_STORAGE="tank", CM_DATA_GIB="8,ro=1")
    rejected("invalid bridge", CM_STORAGE="tank", CM_BRIDGE="vmbr0,firewall=0")
    rejected("bridge vmbr9 does not exist", CM_STORAGE="tank", CM_BRIDGE="vmbr9")
    rejected("invalid address", CM_STORAGE="tank", CM_IP="192.168.1.5")
    rejected("invalid gateway", CM_STORAGE="tank", CM_IP="192.168.1.5/24")
    rejected("answer yes or no", CM_STORAGE="tank", CM_DASHBOARD="maybe")
    rejected("full 40-character commit", CM_STORAGE="tank", CM_REF="main")
    rejected("amd64", CM_STORAGE="tank", FAKE_ARCH="arm64")
    rejected("run on the Proxmox host", pve=False)
    rejected("Cold Memory is not installed in container 120", args="--update 120 --yes")
    print("PASS: Proxmox script rejects bad input, missing space and a declined prompt before changing anything")

    single = host("bash $run --yes >&2; grep 'pct create' $FAKE_LOG", FAKE_ONE_POOL="1", FAKE_ROUTE_DEV="eno1",
                  CM_IP="192.168.1.5/24", CM_GATEWAY="192.168.1.1")
    assert "--mp0 local-lvm:8,mp=" in single and "bridge=vmbr0,ip=192.168.1.5/24,gw=192.168.1.1" in single, single
    for choice, expected in (("yes", "yes"), ("no", "no")):
        found = host("bash $run --yes >&2; if test -s /etc/cold-memory/dashboard-password; then echo yes; else echo no; fi",
                     CM_STORAGE="tank", CM_DASHBOARD=choice)
        assert found.strip() == expected, found
    host("bash $run --yes >&2; bash $run --update 120 --yes --dashboard >&2; "
         "test \"$(stat -c '%U:%G %a' /etc/cold-memory/dashboard-password)\" = 'root:cold-memory 640'; "
         "runuser -u cold-memory -- cold-memory serve-dashboard --password-file /etc/cold-memory/dashboard-password & "
         "for i in 1 2 3 4 5 6 7 8 9; do /bin/sleep 1; "
         "if python3 -c \"import urllib.request as u; assert b'Cold Memory' in u.urlopen('http://127.0.0.1:8080').read()\"; "
         "then exit 0; fi; done; exit 1", CM_STORAGE="tank", CM_DASHBOARD="no")
    for fake in ("FAKE_NO_NET", "FAKE_INSTALL_FAIL"):
        host("bash $run --yes", error="Container 120 was left in place", CM_STORAGE="tank", **{fake: "1"})
    output = host("bash $run --yes >&2; "
                  "cold-memory import --source workspace --version 2 /opt/cold-memory-src/demo/workspace-v2.txt; "
                  ": >$FAKE_LOG; bash $run --update 120 --yes >&2; "
                  "if grep -E 'pct (create|start)' $FAKE_LOG >&2; then exit 1; fi; "
                  "cold-memory recall --version 2 'blue flag'", CM_STORAGE="tank")
    verify_hit(*map(json.loads, output.splitlines()))
    print("PASS: Proxmox script keeps a failed container for inspection, and updates without touching the catalog")


if __name__ == "__main__":
    suite = sys.argv[1:] or ["docker", "guest", "guest-deps", "ssh", "proxmox"]
    for name in suite:
        {"docker": docker_smoke, "guest": guest_smoke, "guest-deps": guest_deps_smoke,
         "ssh": ssh_smoke, "proxmox": proxmox_smoke}[name]()
