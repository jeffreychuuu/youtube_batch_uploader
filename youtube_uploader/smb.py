"""Download source videos from an SMB share into a local staging folder.

When `source` is "smb" in upload_config.json, the share is renamed first
(`prefix-N`) and each renamed video is downloaded right before upload.
Convert runs download under the original share names and never rename the
share. Cleanup flags only ever touch local copies, never the share originals.
"""
import errno
import json
import ntpath
import os
import re
import shutil
import sys
import time
from pathlib import Path

from .config import RENAME_NAMES_FILE, rename_prefix_for
from .files import natural_sort_key
from .state import format_bytes

# Copy in 1 MB chunks so progress is responsive for large videos
CHUNK_SIZE = 1024 * 1024
DEFAULT_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 1
# Keep room for state writes and other small files after a download
SPACE_MARGIN_BYTES = 16 * 1024 * 1024


def free_space(path):
    """Free bytes on the volume holding path, or None when it cannot be read"""
    folder = Path(path)
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def load_name_map(state_file=None):
    """Load the stable prefix+number names; start fresh if missing or corrupt"""
    path = Path(state_file) if state_file else RENAME_NAMES_FILE
    if not path.exists():
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError) as error:
        print(f"[警告] 名稱記錄 {path.name} 無法讀取（{error}），會重新編號。")
        return {}
    if not isinstance(data, dict):
        print(f"[警告] 名稱記錄 {path.name} 格式錯誤，會重新編號。")
        return {}
    return data


def save_name_map(data, state_file=None):
    """Atomically write the prefix+number name map"""
    path = Path(state_file) if state_file else RENAME_NAMES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def name_section(root, kind):
    """Return the per-kind {next_number, files, folders} section"""
    raw = root.get(kind)
    if not isinstance(raw, dict):
        raw = {}
    files = raw.get('files')
    if not isinstance(files, dict):
        files = {}
    next_number = raw.get('next_number')
    if (
        isinstance(next_number, bool)
        or not isinstance(next_number, int)
        or next_number < 1
    ):
        next_number = 1
    raw_folders = raw.get('folders')
    folders = {}
    if isinstance(raw_folders, dict):
        for key, value in raw_folders.items():
            if (
                isinstance(key, str)
                and not isinstance(value, bool)
                and isinstance(value, int)
                and value >= 1
            ):
                folders[key] = value
    section = {'next_number': next_number, 'files': files, 'folders': folders}
    root[kind] = section
    return section


def remote_folder_key(settings):
    """Normalized folder key for an SMB share folder"""
    return unc_path(
        settings['server'], settings['share'], settings['folder']
    ).replace('\\', '/').rstrip('/')


def key_in_folder(key, folder_key):
    """Whether a name-map key belongs to the given folder"""
    norm_key = str(key).replace('\\', '/')
    norm_folder = str(folder_key).replace('\\', '/').rstrip('/')
    if not norm_folder:
        return False
    prefix = norm_folder + '/'
    if norm_folder.startswith('//'):
        return norm_key.casefold().startswith(prefix.casefold())
    return norm_key.startswith(prefix)


def folder_next_number(section, folder_key, prefix):
    """Starting number for one folder, seeded from its stored counter or files"""
    folders = section.get('folders', {})
    stored = folders.get(folder_key)
    if not isinstance(stored, bool) and isinstance(stored, int) and stored >= 1:
        return stored
    next_number = 1
    for key, mapped in section.get('files', {}).items():
        if not key_in_folder(key, folder_key):
            continue
        number = _numbered_name(mapped, prefix)
        if number is not None:
            next_number = max(next_number, number + 1)
    return next_number


def set_folder_next_number(section, folder_key, next_number):
    """Persist both the per-folder counter and legacy top-level next_number"""
    section.setdefault('folders', {})[folder_key] = next_number
    section['next_number'] = next_number


def remote_id(settings, relative):
    """Stable identity for one SMB file, independent of the local filename"""
    base = unc_path(
        settings['server'], settings['share'], settings['folder']
    ).replace('\\', '/')
    return f"{base}/{relative.replace('\\', '/')}"


def renamed_filename(prefix, number, suffix):
    """Prefix is used verbatim, followed by the number and original suffix"""
    return f"{prefix}{number}{suffix}"


def _numbered_name(name, prefix):
    """Number already encoded in a prefix+number filename, or None"""
    match = re.match(r'^' + re.escape(prefix) + r'(\d+)(\.[^.]*)?$', name)
    if not match:
        return None
    return int(match.group(1))


def unc_path(server, share, folder=''):
    """Build a Windows UNC path understood by smbclient"""
    parts = [
        str(server).strip('\\/'),
        str(share).strip('\\/'),
    ]
    cleaned = str(folder).replace('/', '\\').strip('\\')
    if cleaned:
        parts.append(cleaned)
    return '\\\\' + '\\'.join(parts)


def staging_folder(config):
    """Where SMB downloads land: the configured local root_folder"""
    return Path(config['root_folder']).expanduser()


def create_smb_client(settings):
    """Register an SMB session and return the smbclient module"""
    try:
        import smbclient
    except ImportError:
        sys.exit(
            "[錯誤] 未安裝 smbclient，無法經 SMB 下載。\n"
            "        請執行：pip3 install smbclient"
        )

    kwargs = {}
    if settings.get('username'):
        kwargs['username'] = settings['username']
    if settings.get('password'):
        kwargs['password'] = settings['password']
    smbclient.register_session(settings['server'], **kwargs)
    return smbclient


def _part_paths(local_path):
    """Sidecar paths for an in-progress download and its resume metadata"""
    part_path = local_path.with_name(local_path.name + '.part')
    meta_path = part_path.with_name(part_path.name + '.json')
    return part_path, meta_path


def _resume_offset(local_path, remote_path, remote_stat):
    """Bytes of a partial download that still match the current remote file"""
    part_path, meta_path = _part_paths(local_path)
    try:
        part_size = part_path.stat().st_size
    except OSError:
        return 0
    if part_size <= 0 or part_size > remote_stat.st_size:
        return 0
    try:
        with open(meta_path, 'r', encoding='utf-8') as handle:
            meta = json.load(handle)
        same_file = (
            meta.get('remote_path') == remote_path
            and meta.get('size') == remote_stat.st_size
            and abs(float(meta.get('mtime', 0)) - remote_stat.st_mtime) < 0.001
        )
    except (OSError, ValueError, TypeError):
        return 0
    return part_size if same_file else 0


def _discard_partial(part_path, meta_path):
    """Remove a partial download that cannot be resumed"""
    for path in (part_path, meta_path):
        try:
            path.unlink()
        except OSError:
            pass


def _save_part_meta(meta_path, remote_path, remote_stat):
    """Record which remote file version a partial download belongs to"""
    tmp = meta_path.with_name(meta_path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump({
            'remote_path': remote_path,
            'size': remote_stat.st_size,
            'mtime': remote_stat.st_mtime,
        }, handle, ensure_ascii=False)
    os.replace(tmp, meta_path)


def _download_file(client, remote_path, local_path, remote_stat, attempts,
                   offset=None):
    """Download one file, resuming a verified .part file when possible"""
    local_path.parent.mkdir(parents=True, exist_ok=True)
    part_path, meta_path = _part_paths(local_path)
    if offset is None:
        offset = _resume_offset(local_path, remote_path, remote_stat)
    if offset <= 0:
        offset = 0
        _discard_partial(part_path, meta_path)
    else:
        print(
            f"[SMB] 續傳下載: {local_path.name} "
            f"(由 {format_bytes(offset)} 繼續)"
        )
    _save_part_meta(meta_path, remote_path, remote_stat)
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            with client.open_file(remote_path, mode='rb') as source:
                if offset:
                    source.seek(offset)
                with open(part_path, 'ab' if offset else 'wb') as target:
                    shutil.copyfileobj(source, target, CHUNK_SIZE)
            if part_path.stat().st_size != remote_stat.st_size:
                raise OSError("下載大小不符，遠端檔案可能已變更")
            os.replace(part_path, local_path)
            try:
                meta_path.unlink()
            except OSError:
                pass
            try:
                os.utime(
                    local_path,
                    (remote_stat.st_atime, remote_stat.st_mtime),
                )
            except OSError:
                pass
            return
        except OSError as error:
            last_error = error
            if getattr(error, 'errno', None) == errno.ENOSPC:
                # Retrying cannot help while the disk is full; drop the
                # partial file so later videos have room to download.
                _discard_partial(part_path, meta_path)
                raise
            try:
                offset = part_path.stat().st_size
            except OSError:
                offset = 0
            if offset > remote_stat.st_size:
                offset = 0
            if offset == 0:
                _discard_partial(part_path, meta_path)
            if attempt < attempts:
                time.sleep(RETRY_DELAY_SECONDS)

    raise last_error


def list_remote_files(client, remote_root, extensions):
    """List matching remote files in natural order"""
    wanted = {extension.lower() for extension in extensions}
    remote_files = []
    for dirpath, _dirnames, filenames in client.walk(remote_root):
        for name in filenames:
            if ntpath.splitext(name)[1].lower() in wanted:
                remote_files.append(ntpath.join(dirpath, name))
    remote_files.sort(
        key=lambda path: natural_sort_key(ntpath.relpath(path, remote_root))
    )
    return remote_files


def plan_smb_uploads(config, client_factory=None):
    """List SMB upload candidates and assign local names without downloading

    Returns the client and one item per remote video. Each item carries the
    remote/local paths, its stat (when readable) and the stable download name,
    so the caller can download one file at a time right before uploading it.
    """
    settings = config['smb']
    client = (client_factory or create_smb_client)(settings)
    remote_root = unc_path(
        settings['server'], settings['share'], settings['folder']
    )
    local_root = staging_folder(config)
    local_root.mkdir(parents=True, exist_ok=True)
    rename_prefix = rename_prefix_for(config)
    folder_key = remote_folder_key(settings) if rename_prefix else None
    names_root = load_name_map() if rename_prefix else None
    section = (
        name_section(names_root, 'upload')
        if names_root is not None else None
    )
    files = section['files'] if section is not None else {}
    next_number = (
        folder_next_number(section, folder_key, rename_prefix)
        if section is not None else 1
    )

    print(f"[SMB] 連接 {remote_root}")
    print(f"[SMB] 下載到本機（state 會沿用此路徑）：{local_root}")
    if rename_prefix:
        print(f"[SMB] 改名：{rename_prefix}N（持久編號，會改 share 上嘅檔名）")

    remote_files = list_remote_files(
        client, remote_root, config['video_extensions']
    )
    if not remote_files:
        print("[SMB] 遠端資料夾內冇符合格式嘅影片檔案。")
        return {'client': client, 'local_root': local_root, 'items': []}

    print(f"[SMB] 找到 {len(remote_files)} 個影片檔案。")
    occupied = {path.casefold() for path in remote_files}

    def used_numbers():
        numbers = set()
        for key, mapped in files.items():
            if not key_in_folder(key, folder_key):
                continue
            number = _numbered_name(mapped, rename_prefix)
            if number is not None:
                numbers.add(number)
        return numbers

    def allocate(folder, suffix):
        nonlocal next_number
        while True:
            number = next_number
            next_number += 1
            if number in used_numbers():
                continue
            name = renamed_filename(rename_prefix, number, suffix)
            target = ntpath.join(folder, name)
            if target.casefold() in occupied:
                continue
            return name, target

    items = []
    for index, remote_path in enumerate(remote_files, start=1):
        relative = ntpath.relpath(remote_path, remote_root)
        base = ntpath.basename(remote_path)
        folder = ntpath.dirname(remote_path)
        suffix = ntpath.splitext(base)[1]
        if rename_prefix:
            old_id = remote_id(settings, relative)
            filename = files.get(old_id)
            if filename is None:
                matches = [
                    name for key, name in files.items()
                    if ntpath.basename(key.replace('\\', '/')) == base
                ]
                if len(matches) == 1:
                    filename = matches[0]
            if filename is None:
                adopted = _numbered_name(base, rename_prefix)
                if adopted is not None:
                    filename = base
                    next_number = max(next_number, adopted + 1)
            if filename is not None:
                mapped_number = _numbered_name(filename, rename_prefix)
                if mapped_number is not None:
                    next_number = max(next_number, mapped_number + 1)
            if filename is not None and filename != base:
                target = ntpath.join(folder, filename)
                if target.casefold() in occupied:
                    filename = None
            if filename is None:
                filename, target = allocate(folder, suffix)
            target = ntpath.join(folder, filename)
            occupied.add(target.casefold())
            # The new name becomes this file's identity; stale keys that
            # pointed at the same name must not linger.
            for stale in [
                key for key, name in files.items()
                if name == filename and key != old_id
            ]:
                files.pop(stale, None)
            files[old_id] = filename
            local_path = local_root / filename
            described = base if filename == base else f"{base} → {filename}"
            target_relative = ntpath.relpath(target, remote_root)
        else:
            old_id = None
            filename = base
            local_path = local_root.joinpath(*relative.split('\\'))
            described = relative
            target = remote_path
            target_relative = relative
        try:
            remote_stat = client.stat(remote_path)
        except Exception as error:
            print(f"  [警告] 無法讀取 SMB 檔案資料 {described}: {error}")
            remote_stat = None
        items.append({
            'index': index,
            'total': len(remote_files),
            'relative': relative,
            'original_relative': relative,
            'remote_path': remote_path,
            'target_relative': target_relative,
            'target_remote_path': target,
            'filename': filename,
            'rename_remote': target.casefold() != remote_path.casefold(),
            'local_path': local_path,
            'described': described,
            'stat': remote_stat,
            'old_id': old_id,
            'settings': settings if rename_prefix else None,
            'names_root': names_root if rename_prefix else None,
            'section': section,
        })
    if section is not None:
        section['files'] = files
        set_folder_next_number(section, folder_key, next_number)
        save_name_map(names_root)
    return {'client': client, 'local_root': local_root, 'items': items}


def rename_remote_item(item, client):
    """Rename one planned share file and migrate its name-map entry

    Returns True when the share now carries the planned name. Raises OSError
    when another file already uses that name, so the caller can skip it
    instead of overwriting anything on the share.
    """
    if not item.get('rename_remote'):
        return False
    old_path = item['remote_path']
    new_path = item['target_remote_path']
    try:
        client.stat(new_path)
    except Exception:
        pass
    else:
        raise OSError(f"目標檔名已存在：{item['filename']}")
    client.rename(old_path, new_path)
    print(
        f"  [改名] {ntpath.basename(old_path)} → {item['filename']}"
    )
    section = item['section']
    files = section['files']
    files.pop(item['old_id'], None)
    files[remote_id(item['settings'], item['target_relative'])] = (
        item['filename']
    )
    section['files'] = files
    save_name_map(item['names_root'])
    item['relative'] = item['target_relative']
    item['remote_path'] = new_path
    item['rename_remote'] = False
    return True


def download_item(item, client, attempts=DEFAULT_ATTEMPTS):
    """Download one planned SMB item, skipping a same-size local copy"""
    remote_stat = item.get('stat')
    if remote_stat is None:
        remote_stat = client.stat(item['remote_path'])
        item['stat'] = remote_stat
    local_path = item['local_path']
    if (
        local_path.is_file()
        and local_path.stat().st_size == remote_stat.st_size
    ):
        print(
            f"[SMB] 跳過（已存在）: {item['described']} "
            f"({format_bytes(remote_stat.st_size)})"
        )
        return 'skipped'

    part_path, meta_path = _part_paths(local_path)
    offset = _resume_offset(local_path, item['remote_path'], remote_stat)
    if offset <= 0:
        offset = 0
        _discard_partial(part_path, meta_path)

    needed = remote_stat.st_size - offset + SPACE_MARGIN_BYTES
    free = free_space(local_path.parent)
    if free is not None and free < needed:
        freed = ""
        if offset:
            _discard_partial(part_path, meta_path)
            freed = f"，已刪除 {format_bytes(offset)} 部分下載"
        print(
            f"[SMB] 跳過（本機空間不足）: {item['described']} "
            f"(需要 {format_bytes(needed)}，剩 {format_bytes(free)}{freed})"
        )
        return 'skipped_no_space'

    total = format_bytes(remote_stat.st_size)
    if offset:
        print(
            f"[SMB] 續傳 [{item['index']}/{item['total']}] "
            f"{item['described']} "
            f"(由 {format_bytes(offset)} 繼續，共 {total})"
        )
    else:
        print(
            f"[SMB] 下載 [{item['index']}/{item['total']}] "
            f"{item['described']} ({total})"
        )
    _download_file(
        client, item['remote_path'], local_path, remote_stat, attempts,
        offset=offset,
    )
    return 'downloaded'


def fetch_folder(settings, local_folder, extensions, client_factory=None,
                 attempts=DEFAULT_ATTEMPTS):
    """Copy matching files under the configured SMB folder into local_folder

    Files keep their original relative paths and names; the share is never
    modified. Files that already exist locally with the same size are
    skipped, so an interrupted run continues where it stopped.
    """
    client = (client_factory or create_smb_client)(settings)
    remote_root = unc_path(
        settings['server'], settings['share'], settings['folder']
    )
    local_root = Path(local_folder).expanduser()
    local_root.mkdir(parents=True, exist_ok=True)

    print(f"[SMB] 連接 {remote_root}")
    print(f"[SMB] 下載到本機（state 會沿用此路徑）：{local_root}")

    remote_files = list_remote_files(client, remote_root, extensions)
    counts = {'downloaded': 0, 'skipped': 0, 'failed': 0}
    if not remote_files:
        print("[SMB] 遠端資料夾內冇符合格式嘅影片檔案。")
        return counts

    print(f"[SMB] 找到 {len(remote_files)} 個影片檔案。")
    for index, remote_path in enumerate(remote_files, start=1):
        relative = ntpath.relpath(remote_path, remote_root)
        local_path = local_root.joinpath(*relative.split('\\'))
        described = relative
        try:
            remote_stat = client.stat(remote_path)
            if (
                local_path.is_file()
                and local_path.stat().st_size == remote_stat.st_size
            ):
                print(
                    f"[SMB] 跳過（已存在）: {described} "
                    f"({format_bytes(remote_stat.st_size)})"
                )
                counts['skipped'] += 1
                continue

            print(
                f"[SMB] 下載 [{index}/{len(remote_files)}] {described} "
                f"({format_bytes(remote_stat.st_size)})"
            )
            _download_file(
                client, remote_path, local_path, remote_stat, attempts
            )
            counts['downloaded'] += 1
        except Exception as error:
            print(f"  [警告] SMB 下載失敗 {described}: {error}")
            counts['failed'] += 1

    print(
        f"[SMB] 完成：下載 {counts['downloaded']}，"
        f"跳過 {counts['skipped']}，失敗 {counts['failed']}"
    )
    return counts


def stage_config(config, kind, client_factory=None):
    """Download SMB sources into root_folder and point the pipeline at it

    Local sources are returned untouched. Convert runs download the original
    share files and ignore `rename_prefix`; upload runs rename the share
    through `plan_smb_uploads` instead. The share originals are never deleted.
    """
    if kind not in ('convert', 'upload'):
        raise ValueError(f"未知嘅 config 類型: {kind}")
    if config.get('source', 'local') != 'smb':
        return config

    settings = config['smb']
    local_root = staging_folder(config)
    extensions = config[
        'convert_extensions' if kind == 'convert' else 'video_extensions'
    ]
    try:
        fetch_folder(
            settings, local_root, extensions,
            client_factory=client_factory,
        )
    except Exception as error:
        sys.exit(
            f"[錯誤] 無法由 SMB 下載（{settings.get('server')}/"
            f"{settings.get('share')}）：{error}"
        )

    staged = dict(config)
    staged['root_folder'] = str(local_root.resolve())
    return staged
