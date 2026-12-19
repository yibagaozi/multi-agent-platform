"""Deterministic handoff from files and tool observations, never an acceptance verdict."""
import hashlib
import os
import stat
from pathlib import Path


def inventory(runtime, members, owner, limit=200, *, for_digest=False):
    def include(name, *, directory=False):
        if for_digest:
            if name in {'.git', '.hg', '.svn', '.bzr'}:
                return False
            if directory:
                return name not in {'inputs', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
            return name != 'input-manifest.json'
        hidden = name in {'inputs', '__pycache__'} if directory else name == 'input-manifest.json'
        return not name.startswith('.') and not hidden

    def fail_scan(error):
        raise error

    files, errors = [], []
    for aid in [owner, *(a for a in sorted(members) if a != owner)]:
        try:
            root = Path(runtime.create_sandbox(aid).workspace_dir).resolve()
            for parent, directories, names in os.walk(root, followlinks=False, onerror=fail_scan if for_digest else None):
                directories[:] = [name for name in directories if include(name, directory=True)
                    and not (Path(parent) / name).is_symlink()
                    and (Path(parent) / name).resolve().is_relative_to(root)]
                for name in sorted(names):
                    path = Path(parent) / name
                    if not include(name) or path.is_symlink() or not path.resolve().is_relative_to(root):
                        continue
                    if len(files) >= limit:
                        return {'files': files, 'errors': errors, 'truncated': True}
                    files.append({'agent_id': aid, 'path': path.relative_to(root).as_posix(),
                                  'size': path.stat().st_size, 'owner_workspace': aid == owner})
        except Exception as exc:
            errors.append({'agent_id': aid, 'error': str(exc)})
    return {'files': files, 'errors': errors, 'truncated': False}


def workspace_digest(runtime, agent_id):
    """Hash regular workspace files including dot paths, excluding VCS data, caches, inputs and links.

    Over 200 files or 16 MiB in total, or an incomplete scan, returns None
    (unknown). A partial scan never proves that the workspace is unchanged.
    """
    try:
        observed = inventory(runtime, [agent_id], agent_id, for_digest=True)
        if observed['errors'] or observed['truncated']:
            return None
        root = Path(runtime.create_sandbox(agent_id).workspace_dir)
        remaining = 16 * 1024 * 1024
        hashes = {}
        for item in observed['files']:
            path = root / item['path']
            if not stat.S_ISREG(path.lstat().st_mode) or item['size'] > remaining:
                return None
            with path.open('rb') as stream:
                data = stream.read(remaining + 1)
            remaining -= len(data)
            if remaining < 0:
                return None
            hashes[item['path']] = hashlib.sha256(data).digest()
        return hashes
    except Exception:
        # A sandbox lookup can also fail after inventory (e.g. a stopped
        # container). An observation must never interrupt handoff.
        return None


def primary_files(files, limit=5):
    """Prefer owner deliverables and show each relative path once; retain the full inventory separately."""
    rank = {'.html': 0, '.md': 1, '.txt': 2, '.py': 3}
    ordered = sorted(files, key=lambda f: (not f['owner_workspace'],
                     rank.get(Path(f['path']).suffix.lower(), 4), f['path']))
    selected, seen = [], set()
    for item in ordered:
        key = item['path'].replace('\\', '/').casefold()
        if key not in seen:
            seen.add(key)
            selected.append(item)
    return selected[:limit], len(selected)


def _clip(text, limit):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def handoff(task_id, result, observed):
    verification = getattr(result, 'verification', None)
    data = {**observed, 'task_id': task_id, 'source': 'program', 'execution_ok': result.ok,
            'stop_reason': result.stop_reason, 'checks': result.tool_checks,
            'acceptance': 'not_assessed', 'note': 'Files are available observations, not proof of acceptance or of being newly created.'}
    if verification is not None:
        data['verification'] = verification
    status = ('执行正常结束；验收另行评定。' if result.ok else
              f'部分交付：{result.stop_reason}，仍有未完成项。')
    lines = ['程序交付摘要', status]
    selected, unique_count = primary_files(data['files'])
    for item in selected:
        shown = f"{item['agent_id']}/{item['path']}"
        if len(shown) > 90:
            shown = shown[:40] + '…' + shown[-45:]
        suffix = '' if item['owner_workspace'] else '（成员文件，待确认合并）'
        lines.append(f'- {shown}{suffix}')
    if not data['files']:
        lines.append('- 没有观察到可交付文件。')
    if unique_count > len(selected) or data['truncated']:
        lines.append(f'另有 {unique_count - len(selected)} 个文件未展开。' if not data['truncated'] else '文件清单已截短。')
    failed = [c for c in result.tool_checks if not c['ok']]
    if result.tool_checks:
        lines.append(f'工具检查：成功 {len(result.tool_checks) - len(failed)} 次，失败 {len(failed)} 次。')
        if failed:
            lines.append('最近失败：' + failed[-1]['tool'] + ' — ' + ' '.join(failed[-1]['output'].split())[:100])
    if not result.tool_checks:
        lines.append('未记录到代码或测试工具结果。')
    if verification is not None:
        vparts = [f"完成校验：{verification.get('status', 'unknown')}"]
        if verification.get('hard_fails'):
            vparts.append('未通过项：' + '; '.join(verification['hard_fails'])[:160])
        if verification.get('warnings'):
            vparts.append('提示：' + '; '.join(verification['warnings'])[:160])
        if verification.get('unknowns'):
            vparts.append('未知项：' + '; '.join(verification['unknowns'])[:120])
        lines.append('；'.join(vparts))
        if verification.get('review_findings'):
            lines.append('复核发现的问题：')
            lines.extend(f'- {item}' for item in verification['review_findings'])
        if verification.get('open_issues'):
            lines.append('声明的未解决问题：')
            lines.extend(f'- {_clip(item, 200)}' for item in verification['open_issues'][:8])
    outstanding = getattr(result, 'outstanding_issues', None) or []
    if outstanding:
        # Reported back by a teammate's check and never named as fixed or open: do not let them vanish.
        data['outstanding_issues'] = outstanding
        lines.append('队友复核报告的问题，交付前未确认处理：')
        lines.extend(f"- {item['id']}（{item['from']}）：{_clip(item['text'], 200)}" for item in outstanding)
    if data['errors']:
        lines.append(f"文件清单采集异常：{len(data['errors'])} 项，详见报告。")
    lines.append('完整清单和检查记录见交付文件/报告；文件存在不等于验收通过。')
    return data, '\n'.join(lines)
