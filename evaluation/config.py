"""JSON suites; adding a future test requires configuration, not runner edits."""

import copy
import json
import logging
from pathlib import Path

from memory.store import identifier
from orchestrator.agent import AgentSpec
from orchestrator.budget import GoalPolicy

log = logging.getLogger(__name__)
_SPEC_FIELDS = frozenset(AgentSpec.__dataclass_fields__) - {'agent_id', 'system_prompt'}
_POLICY_FIELDS = frozenset(GoalPolicy.__dataclass_fields__)
_WARNED_LEGACY_KEYS: set[tuple[str, str]] = set()
# Settings older suites may still carry. They are ignored; any other unknown key is a typo
# and fails loudly, as it did when the keys went straight into AgentSpec/GoalPolicy.
_LEGACY_KEYS = {
    'spec_overrides': frozenset({'context_mode', 'max_repeat_successes', 'tool_result_chars',
                                 'final_response_retries'}),
    'goal_policy': frozenset({'final_response_calls'}),
}


def _strip_unknown_keys(section: str, cfg: dict, allowed: frozenset[str]) -> None:
    for key in list(cfg):
        if key in allowed:
            continue
        if key not in _LEGACY_KEYS[section]:
            raise ValueError(f"Unknown {section} key: {key}")
        cfg.pop(key)
        tag = (section, key)
        if tag not in _WARNED_LEGACY_KEYS:
            _WARNED_LEGACY_KEYS.add(tag)
            log.warning("Ignoring legacy %s key: %s", section, key)


def validate_suite(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Suite must be a JSON object")
    suite = copy.deepcopy(data)
    if suite.get("version") != 1 or not isinstance(suite.get("scenarios"), list) or not suite["scenarios"]:
        raise ValueError("Expected version=1 and nonempty scenarios")
    seen = set()
    for scene in suite["scenarios"]:
        if not isinstance(scene, dict):
            raise ValueError("Each scenario must be an object")
        sid = identifier(scene["id"])
        if sid in seen:
            raise ValueError(f"Duplicate scenario {sid}")
        seen.add(sid)
        members = scene["members"]
        if not isinstance(members, list) or not all(isinstance(m, dict) for m in members):
            raise ValueError("members must be a list of objects")
        ids = [identifier(m["id"]) for m in members]
        if not ids or len(set(ids)) != len(ids) or scene["lead"] not in ids:
            raise ValueError(f"Invalid roster or lead in {sid}")
        for member in members:
            if not isinstance(member.get("prompt"), str) or not member["prompt"].strip():
                raise ValueError("Each member needs its original role prompt")
            member.setdefault("title", member["id"])
            # Only the lead hands out work. A teammate delegating mid-task waits in a busy
            # teammate's queue and repeats work the lead already assigned.
            member.setdefault("delegates_to", [i for i in ids if i != member["id"]]
                              if member["id"] == scene["lead"] else [])
            if not isinstance(member["delegates_to"], list):
                raise ValueError("delegates_to must be a list of agent IDs")
            if set(member["delegates_to"]) - set(ids):
                raise ValueError("Unknown delegation target")
            if member.get("tools") is not None and not isinstance(member["tools"], list):
                raise ValueError("tools must be a list of runtime tool names")
        tids = set()
        if not isinstance(scene.get("tasks"), list) or not scene["tasks"]:
            raise ValueError("A scenario needs tasks")
        for task in scene["tasks"]:
            if not isinstance(task, dict):
                raise ValueError("Each task must be an object")
            tid = identifier(task["id"])
            if tid in tids or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
                raise ValueError("Invalid task id or prompt")
            tids.add(tid)
            task.setdefault("checks", [])
            outputs = task.pop('required_outputs', [])
            if not isinstance(outputs, list):
                raise ValueError('required_outputs must be a list')
            for path in outputs:
                if not isinstance(path, str) or not path.strip():
                    raise ValueError('required_outputs must contain file path patterns')
                task['checks'].append({'type': 'file_exists', 'path': path})
            task.setdefault("criteria", [])
            if not isinstance(task["checks"], list) or not isinstance(task["criteria"], list):
                raise ValueError("checks and criteria must be lists")
            cids = set()
            for index, criterion in enumerate(task["criteria"]):
                if isinstance(criterion, str):
                    criterion = {"id": f"criterion-{index + 1}", "description": criterion}
                    task["criteria"][index] = criterion
                if not isinstance(criterion, dict):
                    raise ValueError("Each criterion must be text or an object")
                identifier(criterion["id"])
                if criterion["id"] in cids or not criterion.get("description"):
                    raise ValueError("Duplicate or empty criterion")
                cids.add(criterion["id"])
            for check in task["checks"]:
                if not isinstance(check, dict):
                    raise ValueError("Each check must be an object")
                if check.get("type") not in {"file_exists", "file_contains", "run_tests", "run_python"}:
                    raise ValueError("Unsupported rule check")
                if check.get("agent_id", "any") not in [*ids, "any"]:
                    raise ValueError("Unknown check agent")
                if check["type"] in {"run_tests", "run_python"} and check.get("agent_id") not in ids:
                    raise ValueError("Executable checks need a specific agent_id")
                if check["type"] == "file_contains" and not isinstance(check.get("text"), str):
                    raise ValueError("file_contains requires text")
        scene.setdefault("spec_overrides", {"max_steps": 60, "deadline_s": 600})
        settings = scene['spec_overrides']
        if not isinstance(settings, dict):
            raise ValueError('spec_overrides must be an object')
        _strip_unknown_keys('spec_overrides', settings, _SPEC_FIELDS)
        if settings.get('completion', 'text') not in ('text', 'finish'):
            raise ValueError('Invalid AgentSpec setting: completion')
        for key in ('max_steps', 'finalize_steps', 'context_chars'):
            if key in settings and (isinstance(settings[key], bool) or not isinstance(settings[key], int)
                                    or settings[key] < (1 if key == 'max_steps' else 0)):
                raise ValueError('Invalid AgentSpec setting: ' + key)
        if 'goal_policy' in scene:
            if not isinstance(scene['goal_policy'], dict):
                raise ValueError('goal_policy must be an object')
            policy_cfg = dict(scene['goal_policy'])
            _strip_unknown_keys('goal_policy', policy_cfg, _POLICY_FIELDS)
            scene['goal_policy'] = policy_cfg
            GoalPolicy(**policy_cfg)
        if scene.get('network', 'on') not in {'on', 'off'}:
            raise ValueError('network must be on or off')
    return suite


def load_suite(path: str | Path) -> dict:
    suite = validate_suite(json.loads(Path(path).read_text(encoding="utf-8")))
    for scene in suite['scenarios']:
        if scene.get('inputs'):
            scene['inputs'] = str((Path(path).resolve().parent / scene['inputs']).resolve())
    return suite
