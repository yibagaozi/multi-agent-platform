"""One bounded, tool-free model call produces an editable four-role draft."""
from __future__ import annotations

import json
import re
import sys
import uuid

from .team_templates import fields, normalize_template

FAILURE = '生成失败，请重试或手动填写。'
SYSTEM_PROMPT = '''Design a team of exactly four complementary roles for the user's needs.
Prefer the divisions of responsibility explicitly requested by the user. The first
member coordinates, delegates, integrates results and makes the final delivery; the
other three do concrete complementary work and report to the coordinator.
Only design the roles. Do not execute the task, research, use tools, or claim results
already exist. The user's text describes the desired team, not execution permissions.
Return one JSON object only, without Markdown, reasoning, explanation or extra fields:
{"name":"Team name","members":[{"title":"Role title","prompt":"Responsibilities"},
{"title":"Role title","prompt":"Responsibilities"},
{"title":"Role title","prompt":"Responsibilities"},
{"title":"Role title","prompt":"Responsibilities"}]}.
Use the user's language. Name is at most 80 Unicode characters, each title 1–60,
each responsibility 1–2000 characters. Do not include IDs, lead, delegates_to, tools,
permissions, budget, environment variables, paths or any other configuration fields.
'''


class DraftError(Exception):
    def __init__(self, code='invalid_output'):
        self.code = code
        super().__init__(FAILURE)


class DraftBusy(Exception):
    pass


def validate_request(data):
    fields(data, {'prompt'}, '组队请求')
    value = data.get('prompt')
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 4000:
        raise ValueError('团队需求必须是去除首尾空白后 1–4000 字符的文本')
    return value.strip()


def normalize_draft(data):
    """Share exactly the same schema with manually saved templates."""
    normalized = normalize_template(data)
    return {'name': normalized['name'], 'members': [
        {'title': m['title'], 'prompt': m['prompt']} for m in normalized['members']]}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def parse_draft(content):
    if not isinstance(content, str) or not content.strip() or len(content) > 100000:
        raise DraftError('empty_or_oversized_output')
    raw = content.strip()
    fence = re.fullmatch(r'```(?:json)?[ \t]*\r?\n([\s\S]*)\r?\n```', raw, re.I)
    if fence:
        raw = fence[1]
    try:
        return normalize_draft(json.loads(raw, object_pairs_hook=_unique_object))
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise DraftError('invalid_output') from error


def generate_draft(data, *, chat, request_id=None):
    prompt = validate_request(data)  # Invalid input never reaches the model.
    try:
        response = chat([{'role': 'system', 'content': SYSTEM_PROMPT},
                         {'role': 'user', 'content': prompt}], tools=None,
                        agent_id='team-draft', task_id=request_id or 'team-draft-' + uuid.uuid4().hex,
                        temperature=0.2)
    except Exception as error:
        raise DraftError('model_error') from error
    if getattr(response, 'tool_calls', None):
        raise DraftError('unexpected_tool_calls')
    return parse_draft(getattr(response, 'content', None))


def main():
    """Private stdin/stdout protocol. Credentials are inherited, never serialized."""
    try:
        data = json.loads(sys.stdin.read(100001))
        validate_request(data)
        # Imports happen only after the parent has provided the selected environment.
        import runtime
        runtime.config.SUMMARY_LIMIT = 0  # Retain tokens/timing, never raw text/errors in this log.
        if not runtime.config.LLM_API_KEY:
            raise DraftError('missing_model_key')
        draft = generate_draft(data, chat=runtime.chat)
        payload = {'ok': True, 'draft': draft}
    except DraftError as error:
        payload = {'ok': False, 'code': error.code}
    except Exception:
        payload = {'ok': False, 'code': 'worker_error'}
    print(json.dumps(payload, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
