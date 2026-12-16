"""Lossless observer output and immutable, non-executable artifact copies."""

import hashlib
import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class Recorder:
    def __init__(self, directory: Path, run_id: str, scenario_id: str):
        self.directory, self.run_id, self.scenario_id = Path(directory), run_id, scenario_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.stage = "execution"
        self.traces: list[dict] = []
        self.events: list[dict] = []
        self._lock = threading.Lock()

    def _append(self, name, event, collection):
        # Detach mutable lists before a model loop can append to them.
        item = json.loads(json.dumps(event, ensure_ascii=False))
        with self._lock:
            item.update(run_id=self.run_id, scenario_id=self.scenario_id, stage=self.stage)
            item.setdefault("ts", datetime.now(timezone.utc).isoformat())
            item["record_id"] = f"{name}-{len(collection) + 1}"
            with (self.directory / f"{name}.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(item, ensure_ascii=False) + "\n")
            collection.append(item)

    def trace(self, event):
        self._append("trace", event, self.traces)

    def event(self, event):
        self._append("events", event, self.events)


def snapshot_artifacts(sandbox_root: Path, destination: Path, agent_id=None) -> list[dict]:
    manifest = []
    for workspace in sorted(sandbox_root.glob("*/workspace")):
        agent = workspace.parent.name
        if agent_id is not None and agent != agent_id:
            continue
        for parent, dirs, files in os.walk(workspace, followlinks=False):
            dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", ".pytest_cache"}
                       and not (Path(parent) / d).is_symlink()]
            for filename in sorted(files):
                source = Path(parent) / filename
                if source.is_symlink() or not source.is_file():
                    continue
                relative = source.relative_to(workspace)
                target = destination / agent / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                digest = hashlib.sha256()
                with target.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        digest.update(chunk)
                manifest.append({"id": f"artifact:{agent}/{relative.as_posix()}",
                                 "agent_id": agent, "path": relative.as_posix(),
                                 "size": target.stat().st_size, "sha256": digest.hexdigest()})
    write_json(destination / "manifest.json", manifest)
    return manifest


def artifact_evidence(destination: Path, manifest: list[dict], limit: int = 120000) -> list[dict]:
    evidence = []
    for item in manifest:
        path = destination / item["agent_id"] / item["path"]
        entry = {**item, "kind": "artifact"}
        # Snapshot all bytes, but explicitly bound the reviewer prompt, never the archive.
        try:
            with path.open("rb") as stream:
                raw = stream.read(min(24000, max(0, limit)) + 1)
            text = raw.decode("utf-8")
            if "\x00" in text:
                raise UnicodeError("binary file")
            entry["text"] = text[:min(24000, max(0, limit))]
            entry["truncated"] = item["size"] > len(entry["text"].encode("utf-8"))
            limit -= len(entry["text"])
        except UnicodeError:
            entry.update(text="[binary or non-UTF8 artifact; content not reviewed]", truncated=True)
        evidence.append(entry)
    return evidence
