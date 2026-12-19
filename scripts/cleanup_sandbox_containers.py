"""Preview/remove stopped sandboxes whose names and both mounts prove ownership.

Run from any directory: python scripts/cleanup_sandbox_containers.py [--apply]
No force deletion, volume deletion, image deletion, or filesystem deletion is used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone


PROJECT = Path(__file__).resolve().parents[1]


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


def inventory():
    ids = docker("ps", "--all", "--quiet", "--no-trunc").split()
    if not ids:
        return []
    # Keep only ownership metadata; never persist container environment/secrets.
    return [{"id": c["Id"], "name": c["Name"].lstrip("/"),
             "image": c["Config"]["Image"], "state": c["State"]["Status"],
             "mounts": [{"source": m["Source"], "target": m["Destination"],
                         "type": m["Type"]} for m in c["Mounts"]]}
            for c in json.loads(docker("inspect", *ids))]


def owned_stopped(container, project=PROJECT):
    if container["state"] != "exited" or not re.fullmatch(r"multi-agent-sandbox(?::[\w.-]+)?", container["image"]):
        return False
    match = re.fullmatch(r"agent-([0-9a-f]{8})-([A-Za-z0-9][A-Za-z0-9_-]*)", container["name"])
    if not match:
        return False
    mounts = {m["target"]: Path(m["source"]).resolve()
              for m in container["mounts"] if m["type"] == "bind"}
    workspace, team = mounts.get("/workspace"), mounts.get("/team.git")
    if workspace is None or team is None:
        return False
    root = workspace.parent.parent
    project = project.resolve()
    return (root != project and root.is_relative_to(project)
            and workspace == root / match[2] / "workspace"
            and team == root / "team.git"
            and hashlib.sha1(str(root).encode()).hexdigest()[:8] == match[1]
            and all(path.is_relative_to(project) for path in mounts.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Remove verified stopped containers")
    args = parser.parse_args()
    before = inventory()
    targets = [c for c in before if owned_stopped(c)]
    directory = PROJECT / ".evaluation" / "container-cleanup"
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    report = directory / f"{timestamp}.json"
    audit = {"project": str(PROJECT), "apply": args.apply, "before": before,
             "targets": [c["id"] for c in targets], "removed": []}
    report.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"verified_stopped": len(targets), "others_preserved": len(before) - len(targets),
                      "groups": sorted({c["name"].split("-")[1] for c in targets}),
                      "audit": str(report)}, ensure_ascii=False))
    if args.apply:
        # Reinspect just before removal; a running container is also protected by rm without --force.
        current = {c["id"]: c for c in inventory()}
        for target in targets:
            candidate = current.get(target["id"])
            if candidate is None or not owned_stopped(candidate):
                raise RuntimeError(f"Container changed; refusing deletion: {target['name']}")
            docker("rm", target["id"])
            audit["removed"].append(target["id"])
            report.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        after = inventory()
        audit["after"] = after
        other_ids = {c["id"] for c in before} - set(audit["targets"])
        audit["missing_other_ids"] = sorted(other_ids - {c["id"] for c in after})
        report.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"removed": len(audit["removed"]),
                          "missing_other_ids": audit["missing_other_ids"]}))


if __name__ == "__main__":
    main()
