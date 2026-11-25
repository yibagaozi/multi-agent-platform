"""Import text specifications and supplied data, never execute imported content."""
import hashlib
import json
import re
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath

from .config import validate_suite

MAX_BYTES, MAX_FILES = 32 * 1024 * 1024, 256
EXCLUDED = {'.git', '.env', '.venv', '__pycache__', '__MACOSX', '.evaluation'}


def safe_name(name):
    path = PurePosixPath(name.replace('\\', '/'))
    if path.is_absolute() or any(p in {'..', ''} or ':' in p for p in path.parts):
        raise ValueError('Unsafe input path')
    return path


def allowed(path):
    return not any(p in EXCLUDED or p.startswith('.env.') or p.startswith('._') for p in path.parts)


def parse_roles(text):
    roster = re.findall(r'^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|', text, re.M)
    prompts = re.findall(r'```text\s*\n(.*?)```', text, re.S)
    if not roster or len(roster) != len(prompts):
        raise ValueError('Role file needs matching | `agent-id` | title | rows and ```text prompt blocks; otherwise provide suite JSON')
    return [{'id': aid, 'title': title, 'prompt': prompt.strip()}
            for (aid, title), prompt in zip(roster, prompts)]


def task_text(text):
    blocks = re.findall(r'```text\s*\n(.*?)```', text, re.S)
    if len(blocks) > 1:
        raise ValueError('Ambiguous task: multiple text blocks; use suite JSON to specify the task')
    return blocks[0].strip() if blocks else text.strip()


def prepare_suite(out, zip=None, roles=None, task=None, input_dir=None):
    if bool(zip) == bool(roles) or (zip and (task or input_dir)):
        raise ValueError('Use --zip OR --roles with --task and optional --input-dir')
    destination = Path(out).resolve()
    if destination.exists():
        raise ValueError('Output must be a new directory; existing records are never overwritten')
    scenes, files, originals = [], {}, {}
    if zip:
        with zipfile.ZipFile(zip) as archive:
            infos = [i for i in archive.infolist() if not i.is_dir()]
            if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_BYTES:
                raise ValueError('Task archive exceeds 256 files / 32 MiB limit')
            names = {}
            for info in infos:
                path = safe_name(info.filename)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError('Task archive contains a symbolic link')
                if not allowed(path):
                    continue
                key = path.as_posix()
                if key.casefold() in {n.casefold() for n in names}:
                    raise ValueError('Duplicate archive input path')
                names[key] = archive.read(info)
            role_files = sorted(n for n in names if Path(n).name == '01_role_initialization.md')
            if not role_files:
                raise ValueError('No 01_role_initialization.md found; use --roles/--task or suite JSON')
            for index, role_path in enumerate(role_files, 1):
                folder = PurePosixPath(role_path).parent
                sid = 'scene-' + str(index)
                roster = parse_roles(names[role_path].decode('utf-8-sig'))
                tasks = sorted(n for n in names if PurePosixPath(n).parent == folder
                               and re.match(r'\d+_task.*\.md$', Path(n).name, re.I))
                if not tasks:
                    raise ValueError('No numbered task markdown files next to ' + role_path)
                scenes.append(_scene(sid, roster, [task_text(names[n].decode('utf-8-sig')) for n in tasks]))
                for name, data in names.items():
                    path = PurePosixPath(name)
                    if path.is_relative_to(folder) and name not in [role_path, *tasks]:
                        files[(sid, path.relative_to(folder).as_posix())] = data
                originals[(sid, 'roles.md')] = names[role_path]
                for number, name in enumerate(tasks, 1):
                    originals[(sid, f'task-{number}.md')] = names[name]
    else:
        if not task:
            raise ValueError('At least one --task is required')
        roster = parse_roles(Path(roles).read_text(encoding='utf-8-sig'))
        scenes.append(_scene('scene-1', roster, [task_text(Path(t).read_text(encoding='utf-8-sig')) for t in task]))
        originals[('scene-1', 'roles.md')] = Path(roles).read_bytes()
        for number, path in enumerate(task, 1):
            originals[('scene-1', f'task-{number}.md')] = Path(path).read_bytes()
        if input_dir:
            root = Path(input_dir).resolve()
            if not root.is_dir():
                raise ValueError('input-dir must be a directory')
            total = 0
            for path in root.rglob('*'):
                relative = path.relative_to(root)
                if not allowed(relative):
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    raise ValueError('Inputs must not contain symbolic links')
                if path.is_file():
                    total += path.stat().st_size
                    if total > MAX_BYTES or len(files) >= MAX_FILES:
                        raise ValueError('Inputs exceed 256 files / 32 MiB limit')
                    files[('scene-1', relative.as_posix())] = path.read_bytes()
    if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
        raise ValueError('Inputs exceed 256 files / 32 MiB limit')
    # Stable per-pack namespaces: repeat runs can learn, unrelated "scene 1" packs cannot leak context.
    namespaces = {}
    for scene in scenes:
        sid = scene['id']
        digest = hashlib.sha256()
        for collection in (originals, files):
            for (owner, relative), data in sorted(collection.items()):
                if owner == sid:
                    digest.update(relative.encode('utf-8') + b'\0' + data + b'\0')
        namespaces[sid] = sid + '-' + digest.hexdigest()[:10]
        scene['id'] = namespaces[sid]
    files = {(namespaces[sid], relative): data for (sid, relative), data in files.items()}
    originals = {(namespaces[sid], relative): data for (sid, relative), data in originals.items()}
    suite = validate_suite({'version': 1, 'title': 'Prepared classroom tasks', 'scenarios': scenes})
    for (sid, relative), data in files.items():
        target = destination / 'inputs' / sid / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for (sid, relative), data in originals.items():
        target = destination / 'originals' / sid / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for scene in suite['scenarios']:
        inputs = destination / 'inputs' / scene['id']
        inputs.mkdir(parents=True, exist_ok=True)
        scene['inputs'] = 'inputs/' + scene['id']
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / 'suite.json'
    target.write_text(json.dumps(suite, ensure_ascii=False, indent=2), encoding='utf-8')
    return target


def _scene(sid, roster, prompts):
    return {'id': sid, 'lead': roster[0]['id'], 'members': roster, 'network': 'off',
            'tasks': [{'id': f'task-{i}', 'prompt': prompt,
                       'criteria': ['Fulfil the supplied task and confirmed human requirements with verifiable artifacts and checks; disclose missing evidence.'],
                       'checks': []} for i, prompt in enumerate(prompts, 1)]}


def stage_inputs(source, runtime, lead, archive=None):
    root = Path(source).resolve()
    if not root.is_dir():
        raise ValueError('Supplied input directory missing')
    workspace = runtime.create_sandbox(lead).workspace_dir
    manifest, total = [], 0
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root)
        if not allowed(relative):
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError('Inputs must not contain symbolic links')
        if not path.is_file():
            continue
        total += path.stat().st_size
        if total > MAX_BYTES or len(manifest) >= MAX_FILES:
            raise ValueError('Supplied inputs exceed limit')
        target = workspace / 'inputs' / relative
        if target.exists():
            raise ValueError('Refusing to overwrite a staged input')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        if archive is not None:
            archived = Path(archive) / relative
            archived.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, archived)
        manifest.append({'path': relative.as_posix(), 'sha256': hashlib.sha256(target.read_bytes()).hexdigest()})
    (workspace / 'input-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    for name, args in [('git_submit', {'message': 'Stage supplied task inputs'}), ('git_publish', {})]:
        result = runtime.execute_tool(lead, 'setup-inputs', name, args)
        if not result.ok:
            raise RuntimeError('Input staging failed: ' + result.output)
    return manifest
