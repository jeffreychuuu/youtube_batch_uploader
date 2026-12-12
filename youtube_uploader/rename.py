"""Stable prefix+number renaming for local and mounted sources."""
import re
from pathlib import Path

from .config import rename_prefix_for
from .smb import (
    folder_next_number, key_in_folder, load_name_map, name_section,
    remote_folder_key, remote_id, renamed_filename, save_name_map,
    set_folder_next_number,
)


def _folder_parts(folder):
    return [
        part for part in str(folder).replace('/', '\\').split('\\') if part
    ]


def _root_matches_folder(root, folder):
    """Whether a mount root corresponds to the configured SMB folder"""
    parts = _folder_parts(folder)
    if not parts or len(parts) > len(root.parts):
        return False
    return (
        [part.casefold() for part in root.parts[-len(parts):]]
        == [part.casefold() for part in parts]
    )


def _folder_key(settings, root):
    """Canonical folder key for per-folder rename numbering"""
    resolved_root = root.resolve()
    if _root_matches_folder(resolved_root, settings.get('folder', '')):
        return remote_folder_key(settings)
    return str(resolved_root)


def _source_id(settings, root, path):
    """Stable identity for a file, matching the SMB download name map"""
    resolved = path.resolve()
    root = root.resolve()
    if _root_matches_folder(root, settings.get('folder', '')):
        try:
            relative = '\\'.join(resolved.relative_to(root).parts)
        except ValueError:
            pass
        else:
            return remote_id(settings, relative)
    return str(resolved)


def _map_key(settings, root, path, files, allow_basename=False):
    """Name-map key for a file, falling back to its basename on mount"""
    key = _source_id(settings, root, path)
    if key in files or not allow_basename:
        return key
    name = path.name
    matches = [
        existing for existing in files
        if Path(existing.replace('\\', '/')).name == name
    ]
    if len(matches) == 1:
        return matches[0]
    return key


def _numbered_name(name, prefix):
    """Number already encoded in a prefix+number filename, or None"""
    match = re.match(r'^' + re.escape(prefix) + r'(\d+)(\.[^.]*)?$', name)
    if not match:
        return None
    return int(match.group(1))


def order_jobs_by_rename_number(jobs, config):
    """Order jobs by their stored prefix number, i.e. the source's own order

    Numbers are assigned once in the folder's natural filename order, so
    sorting the queue by that number keeps renames and uploads in the same
    sequence even after the prefix text sorts after the unrenamed camera
    names. Jobs without a number keep their natural order at the end.
    """
    settings = config.get('smb', {})
    prefix = rename_prefix_for(config)
    if not prefix or config.get('source') not in ('local', 'mount', 'smb'):
        return jobs
    root = Path(config['root_folder']).expanduser()
    names = name_section(load_name_map(), 'upload')['files']

    def number_of(job):
        paths = job['files']
        if len(paths) != 1:
            return None
        adopted = _numbered_name(paths[0].name, prefix)
        if adopted is not None:
            return adopted
        mapped = names.get(_map_key(
            settings, root, paths[0], names,
            allow_basename=config.get('source') == 'mount',
        ))
        if not mapped:
            return None
        return _numbered_name(mapped, prefix)

    numbered = []
    rest = []
    for job in jobs:
        number = number_of(job)
        if number is None:
            rest.append(job)
        else:
            numbered.append((number, len(numbered), job))
    numbered.sort(key=lambda item: (item[0], item[1]))
    return [job for _, _, job in numbered] + rest


def plan_source_renames(jobs, config):
    """Plan stable prefix+number renames for local or mounted sources"""
    settings = config.get('smb', {})
    prefix = rename_prefix_for(config)
    if not prefix:
        return {'items': [], 'prefix': '', 'names_root': None}

    root = Path(config['root_folder']).expanduser()
    folder_key = _folder_key(settings, root)
    names_root = load_name_map()
    section = name_section(names_root, 'upload')
    files = dict(section['files'])
    next_number = folder_next_number(section, folder_key, prefix)

    used = set()
    for key, name in files.items():
        if not key_in_folder(key, folder_key):
            continue
        number = _numbered_name(name, prefix)
        if number is not None:
            used.add(number)
    planned = set()

    def allocate(suffix):
        nonlocal next_number
        while True:
            number = next_number
            next_number += 1
            target = renamed_filename(prefix, number, suffix)
            if number in used or target in planned:
                continue
            used.add(number)
            planned.add(target)
            return target

    items = []
    for job in jobs:
        if len(job['files']) != 1:
            continue
        old_path = job['files'][0]
        old_id = _map_key(
            settings, root, old_path, files,
            allow_basename=config.get('source') == 'mount',
        )
        current = old_path.name
        mapped = files.get(old_id)

        if mapped:
            mapped_number = _numbered_name(mapped, prefix)
            if mapped_number is not None:
                used.add(mapped_number)
                next_number = max(next_number, mapped_number + 1)
            target_name = mapped
            target_path = old_path.with_name(target_name)
            if target_path.exists() and target_path != old_path:
                target_name = allocate(old_path.suffix)
                target_path = old_path.with_name(target_name)
        else:
            adopted = _numbered_name(current, prefix)
            if adopted is not None and adopted not in used:
                used.add(adopted)
                next_number = max(next_number, adopted + 1)
                planned.add(current)
                items.append({
                    'job': job,
                    'old_path': old_path,
                    'new_path': old_path,
                    'new_name': current,
                    'old_id': old_id,
                    'rename': False,
                })
                continue
            target_name = allocate(old_path.suffix)

        target_path = old_path.with_name(target_name)
        while target_path.exists() and target_path != old_path:
            target_name = allocate(old_path.suffix)
            target_path = old_path.with_name(target_name)

        planned.add(target_name)
        items.append({
            'job': job,
            'old_path': old_path,
            'new_path': target_path,
            'new_name': target_name,
            'old_id': old_id,
            'rename': target_path != old_path,
        })

    return {
        'items': items,
        'prefix': prefix,
        'settings': settings,
        'root': root,
        'folder_key': folder_key,
        'names_root': names_root,
        'section': section,
        'files': files,
        'next_number': next_number,
    }


def apply_source_rename(plan, item):
    """Apply one rename item and persist its name-map change immediately

    Returns {old resolved path: new resolved path} when a file was moved.
    """
    settings = plan['settings']
    root = plan['root']
    files = plan['files']
    job = item['job']
    old_path = item['old_path']
    new_path = item['new_path']
    new_name = item['new_name']
    old_id = item['old_id']
    changed = False
    renames = {}

    if item['rename']:
        if new_path.exists() and new_path != old_path:
            print(f"  [改名] 跳過（目標已存在）: {new_name}")
            return {}
        try:
            old_path.rename(new_path)
        except OSError as error:
            print(f"  [警告] 無法改名 {old_path.name}: {error}")
            return {}
        print(f"  [改名] {old_path.name} → {new_name}")
        renames[str(old_path.resolve())] = str(new_path.resolve())
        files.pop(old_id, None)
        files[_source_id(settings, root, new_path)] = new_name
        job['files'] = [new_path]
        changed = True
    elif files.get(old_id) != new_name:
        files[old_id] = new_name
        changed = True

    job['title'] = Path(new_name).stem
    job['display_name'] = new_name

    if changed:
        section = plan['section']
        section['files'] = files
        set_folder_next_number(
            section, plan['folder_key'], plan['next_number']
        )
        save_name_map(plan['names_root'])
    return renames


def apply_source_renames(plan):
    """Apply every item in a rename plan, one file at a time"""
    renames = {}
    for item in plan.get('items') or []:
        renames.update(apply_source_rename(plan, item))
    return renames
