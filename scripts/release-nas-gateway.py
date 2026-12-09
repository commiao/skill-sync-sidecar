#!/usr/bin/env python3
"""Publish one frozen mainline commit to the NAS Gateway; never release Mac jobs.

The human batch worker runs the complete default release gate before invoking
this script. This entry independently binds the checkout, source archive, image,
backup and actual HTTP result to that same commit. No credentials are printed.
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
import urllib.request
import uuid

NAS = "commiao@100.123.208.32"
ROOT = "/volume1/docker/skill-sync-gateway"
DOCKER = "/var/packages/ContainerManager/target/usr/bin/docker"
URL = "http://100.123.208.32:8765"
RESERVED = {".env", ".git", ".deploy-staging", "backups", "deployed-commit.txt"}


class ReleaseError(RuntimeError):
    pass


def run(command, *, cwd=None, data=None, capture=False, timeout=1800):
    result = subprocess.run(command, cwd=cwd, input=data, stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None, timeout=timeout)
    if result.returncode:
        raise ReleaseError(f"command failed rc={result.returncode}: {shlex.join(command[:3])}")
    return result.stdout if capture else b""


def git(repo, *args):
    return run(["git", "-C", str(repo), *args], capture=True).decode().strip()


def archive(repo, sha):
    return run(["git", "-C", str(repo), "archive", sha], capture=True)


def archive_files(raw):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as stream:
        for member in stream.getmembers():
            name = member.name
            path = Path(name)
            if (path.is_absolute() or ".." in path.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)
                    or path.parts[0] in RESERVED):
                raise ReleaseError("unsafe or reserved archive path")
            if member.isdir():
                continue
            if not member.isfile():
                raise ReleaseError("release archive must contain regular source files only")
            files[name] = stream.extractfile(member).read()
    for required in ("Dockerfile", "examples/docker-compose.gateway.yml", "src/skill_sync_sidecar/dashboard.py"):
        if required not in files:
            raise ReleaseError(f"missing release source: {required}")
    return files


def html_hash(files):
    tree = ast.parse(files["src/skill_sync_sidecar/dashboard.py"].decode())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DASHBOARD_HTML" for t in node.targets):
            return hashlib.sha256(ast.literal_eval(node.value).encode()).hexdigest()
    raise ReleaseError("dashboard HTML constant missing")


def manifest(files):
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))


def ssh(command, *, data=None, capture=False):
    return run(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
                NAS, command], data=data, capture=capture)


def verify_http(expected):
    with urllib.request.urlopen(URL + "/healthz", timeout=15) as response:
        if json.load(response).get("ok") is not True:
            raise ReleaseError("actual Gateway health failed")
    with urllib.request.urlopen(URL + "/", timeout=15) as response:
        if hashlib.sha256(response.read()).hexdigest() != expected:
            raise ReleaseError("actual Gateway HTML differs from frozen source")


def verify_batch(batch_id, sha):
    if not re.fullmatch(r"[0-9a-f]{16}", batch_id or ""):
        raise ReleaseError("requires a real human deployment batch; use the task-hub release board")
    # This is read-only; the publisher cannot create or claim a human batch.
    request = urllib.request.Request("http://100.123.208.32:17173/deployment-batches")
    with urllib.request.urlopen(request, timeout=15) as response:
        batches = json.load(response).get("batches", [])
    batch = next((item for item in batches if item.get("id") == batch_id), None)
    if not batch or batch.get("status") != "running" or batch.get("claimed_by") != "deploy-worker@mac":
        raise ReleaseError("batch is not running under the dedicated deployment worker")
    if not batch.get("requested_by"):
        raise ReleaseError("batch has no recorded human requester")
    if batch.get("snapshots", {}).get("skill-sync-sidecar") != sha:
        raise ReleaseError("frozen batch commit differs from the candidate")
    events = batch.get("events", [])
    for phase in ("preflight", "full-tests"):
        if not any(e.get("project") == "skill-sync-sidecar" and e.get("phase") == phase
                   and e.get("result") == "passed" and e.get("commit") == sha for e in events):
            raise ReleaseError("formal batch has no matching " + phase + " pass")
    return {"id": batch_id, "requested_by": batch.get("requested_by"), "claimed_by": batch["claimed_by"], "commit": sha}


def publish(repo, sha, evidence, batch_id):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ReleaseError("a full frozen commit SHA is required")
    batch = verify_batch(batch_id, sha)
    if git(repo, "rev-parse", "HEAD") != sha or git(repo, "status", "--porcelain"):
        raise ReleaseError("release must run from the clean checkout of the frozen SHA")
    git(repo, "fetch", "origin", "main")
    git(repo, "merge-base", "--is-ancestor", sha, "origin/main")
    initial = ssh(f"cd {ROOT} && cat deployed-commit.txt && sudo -n {DOCKER} inspect --format '{{{{.Image}}}}' skill-sync-gateway", capture=True).decode().splitlines()
    if len(initial) != 2 or not re.fullmatch(r"[0-9a-f]{40}", initial[0]) or not re.fullmatch(r"sha256:[0-9a-f]{64}", initial[1]):
        raise ReleaseError("invalid production commit/image baseline")
    old, old_image = initial
    git(repo, "merge-base", "--is-ancestor", old, sha)
    candidate_tar, old_tar = archive(repo, sha), archive(repo, old)
    candidate, previous = archive_files(candidate_tar), archive_files(old_tar)
    compose = "examples/docker-compose.gateway.yml"
    if candidate[compose] != previous[compose]:
        raise ReleaseError("Gateway batch cannot change Compose or observer configuration")
    expected = html_hash(candidate)
    evidence.mkdir(parents=True, exist_ok=False, mode=0o700)
    summary = {"target_commit": sha, "previous_commit": old, "previous_image": old_image,
               "surface": "NAS Gateway only", "batch": batch, "html_sha256": expected, "status": "preparing"}
    summary_file = evidence / "release.json"
    summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    if old == sha:
        ssh(f"cd {ROOT} && sha256sum -c -", data=manifest(candidate).encode())
        verify_http(expected)
        summary["status"] = "already_deployed"
        summary_file.write_text(json.dumps(summary, indent=2) + "\n")
        return summary
    release_id = "batch-" + sha[:12] + "-" + uuid.uuid4().hex[:8]
    stage = ROOT + "/.deploy-staging/" + release_id
    summary["release_id"] = release_id
    summary["nas_backup"] = ROOT + "/backups/" + release_id
    summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix="sidecar-nas-source-") as temp:
        source = Path(temp)
        (source / "candidate.tar").write_bytes(candidate_tar)
        (source / "old-source.tar").write_bytes(old_tar)
        (source / "candidate-files.sha256").write_text(manifest(candidate))
        (source / "old-files.sha256").write_text(manifest(previous))
        for name, values in (("added-files.list", set(candidate) - set(previous)), ("removed-files.list", set(previous) - set(candidate))):
            (source / name).write_text("".join(item + "\n" for item in sorted(values)))
        ssh(f"umask 077; mkdir -m 700 {shlex.quote(stage)}")
        run(["scp", "-O", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
             *[str(path) for path in sorted(source.iterdir())], NAS + ":" + stage + "/"])
    remote_script = (repo / "deploy/nas-gateway-release.sh").read_bytes()
    for phase in ("prepare", "publish"):
        command = shlex.join(["sh", "-s", "--", phase, ROOT, DOCKER, stage, old, old_image, sha, html_hash(previous), expected])
        ssh(command, data=remote_script)
        summary["status"] = "prepared" if phase == "prepare" else "deployed"
        summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    verify_http(expected)
    final = ssh(f"cd {ROOT} && cat deployed-commit.txt && sudo -n {DOCKER} inspect --format '{{{{.Image}}}}' skill-sync-gateway", capture=True).decode().splitlines()
    if len(final) != 2 or final[0] != sha:
        raise ReleaseError("actual production marker changed during acceptance")
    summary.update(status="verified", image=final[1])
    summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    # The collector consumes a verified measurement, never a guessed SHA.
    drift = Path.home() / ".cache/skill-sync-sidecar/source-drift.status"
    drift.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    drift.with_suffix(".tmp").write_text(f"{stamp}\tok\t{sha} NAS Gateway source and HTTP verified\n")
    drift.with_suffix(".tmp").replace(drift)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha", help="full mainline SHA frozen by the human batch")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    log_root = Path(os.environ.get("SKILL_SYNC_NAS_RELEASE_EVIDENCE", Path.home() / ".local/state/skill-sync-sidecar/nas-releases"))
    evidence = log_root / (args.sha[:12] + "-" + uuid.uuid4().hex[:8])
    try:
        result = publish(repo, args.sha, evidence, os.environ.get("FLEET_OPS_DEPLOY_BATCH_ID", ""))
    except (ReleaseError, OSError, subprocess.SubprocessError) as exc:
        receipt = evidence / "release.json"
        if receipt.exists():
            state = json.loads(receipt.read_text())
            state.update(status="failed", error=str(exc), last_completed_stage=state.get("status"))
            receipt.write_text(json.dumps(state, indent=2) + "\n")
        print(f"nas_release=failed detail={exc} evidence={evidence}", flush=True)
        return 1
    print(json.dumps({**result, "evidence": str(evidence)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
