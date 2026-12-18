"""Immutable local four-role templates; all execution still uses normal scenes."""
from __future__ import annotations

import copy
import json
import os
import re
import uuid
from pathlib import Path

from .config import validate_suite

MEMBER_IDS = ('lead', 'member1', 'member2', 'member3')
TEMPLATE_ID = re.compile(r'custom-[0-9a-f]{32}\Z')
SESSION_ID = re.compile(r'chat-[0-9a-f]{12}\Z')
MEMORY_POLICY = 'session_namespace'


def fields(data, allowed, label):
    if not isinstance(data, dict):
        raise ValueError(f'{label} 必须是对象')
    unknown = set(data) - set(allowed)
    if unknown:
        raise ValueError(f'{label} 不接受字段：' + ', '.join(sorted(unknown)))


def text(value, label, maximum, *, default=None):
    if default is not None and (value is None or value == ''):
        return default
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f'{label} 必须为 1–{maximum} 字符的非空文本')
    return value  # Keep the user's original role text, including Unicode and newlines.


def criteria(values):
    if not isinstance(values, list) or len(values) > 20:
        raise ValueError('验收要求必须是列表，最多 20 项')
    return [{'id': f'criterion-{i + 1}', 'description': text(value, '验收要求', 2000)}
            for i, value in enumerate(values)]


def normalize_template(data):
    fields(data, {'name', 'members'}, '团队模板')
    members = data.get('members')
    if not isinstance(members, list) or len(members) != 4:
        raise ValueError('自定义团队必须恰好包含四名成员')
    result = []
    for aid, member in zip(MEMBER_IDS, members):
        fields(member, {'title', 'prompt'}, '成员')
        result.append({'id': aid, 'title': text(member.get('title'), '角色名称', 60),
                       'prompt': text(member.get('prompt'), '职责说明', 2000),
                       'delegates_to': list(MEMBER_IDS[1:]) if aid == 'lead' else []})
    return {'schema_version': 1, 'name': text(data.get('name'), '团队名称', 80, default='自定义团队'),
            'lead': 'lead', 'members': result}


class TeamTemplates:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, data):
        template = normalize_template(data)
        template['template_id'] = 'custom-' + uuid.uuid4().hex
        target = self.root / (template['template_id'] + '.json')
        temporary = self.root / ('.' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('x', encoding='utf-8') as stream:
                json.dump(template, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return template

    def get(self, template_id):
        if not isinstance(template_id, str) or not TEMPLATE_ID.fullmatch(template_id):
            raise ValueError('非法团队模板 ID')
        path = self.root / (template_id + '.json')
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 100000:
            raise ValueError('团队模板不存在或不可读取')
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            fields(data, {'schema_version', 'template_id', 'name', 'lead', 'members'}, '保存的团队模板')
            if data.get('schema_version') != 1 or data.get('template_id') != template_id or data.get('lead') != 'lead':
                raise ValueError('无效团队模板')
            members = data.get('members')
            if not isinstance(members, list) or len(members) != 4:
                raise ValueError('无效团队成员')
            for aid, member in zip(MEMBER_IDS, members):
                fields(member, {'id', 'title', 'prompt', 'delegates_to'}, '保存的成员')
                if member.get('id') != aid or member.get('delegates_to') != (list(MEMBER_IDS[1:]) if aid == 'lead' else []):
                    raise ValueError('非法成员 ID 或委派关系')
            expected = normalize_template({'name': data['name'], 'members': [
                {'title': m['title'], 'prompt': m['prompt']} for m in members]})
            return {**expected, 'template_id': template_id}
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise ValueError('损坏的团队模板') from error

    def list(self):
        result = []
        for path in sorted(self.root.glob('custom-*.json')):
            try:
                result.append(self.get(path.stem))
            except (ValueError, OSError):
                continue
        return result


def template_scene(template, task, acceptance_criteria=None):
    scene = {'id': template['template_id'], 'name': template['name'], 'lead': 'lead',
             'members': copy.deepcopy(template['members']), 'tasks': [
                 {'id': 'chat-initial', 'prompt': text(task, '任务正文', 20000), 'checks': [],
                  'criteria': criteria(acceptance_criteria if acceptance_criteria is not None else [])}]}
    return validate_suite({'version': 1, 'scenarios': [scene]})['scenarios'][0]


def isolate_session(scene, session_id):
    """Safe v1: no cross-session retrieval until project-aware filtering is available."""
    if not SESSION_ID.fullmatch(session_id):
        raise ValueError('Invalid session ID')
    result = copy.deepcopy(scene)
    result['id'] = result['id'] + '-' + session_id
    return validate_suite({'version': 1, 'scenarios': [result]})['scenarios'][0]
