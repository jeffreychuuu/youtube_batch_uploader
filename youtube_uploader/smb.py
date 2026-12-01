"""Download source videos from an SMB share into a local staging folder.

When `source` is "smb" in convert_config.json or upload_config.json, every
matching video is downloaded to `root_folder` first and the rest of the
pipeline runs against that local copy. Cleanup flags such as
`remove_local_after_upload` only ever touch the local copy, never the SMB
original.
"""
import errno
import json
import ntpath
import os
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
# Name of the pre-rename record, kept as a sibling of RENAME_NAMES_FILE
LEGACY_NAMES_FILE_NAME = 'smb_names.json'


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
    """Load the stable prefix+number names; start fresh if missing or corrupt

    Without an explicit state_file, falls back to the legacy
    `smb_names.json` when `rename_names.json` does not exist yet, so old
    numbering survives the rename.
    """
    path = Path(state_file) if state_file else RENAME_NAMES_FILE
    if state_file is None and not path.exists():
        legacy = path.with_name(LEGACY_NAMES_FILE_NAME)
        if legacy.exists():
            path = legacy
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
    """Atomically write the prefix+number name map

    Also migrates the legacy `smb_names.json` into `rename_names.json`
    (write first, then drop the old file).
    """
    path = Path(state_file) if state_file else RENAME_NAMES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    if state_file is None:
        legacy = path.with_name(LEGACY_NAMES_FILE_NAME)
        if legacy.exists() and legacy != path:
            try:
                legacy.unlink()
            except OSError:
                pass


def name_section(root, kind):
    """Return the per-kind {next_number, files} section, creating defaults"""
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
    section = {'next_number': next_number, 'files': files}
    root[kind] = section
    return section


def remote_id(settings, relative):
    """Stable identity for one SMB file, independent of the local filename"""
    base = unc_path(
        settings['server'], settings['share'], settings['folder']
    ).replace('\\', '/')
    return f"{base}/{relative.replace('\\', '/')}"


def renamed_filename(prefix, number, suffix):
    """Prefix is used verbatim, followed by the number and original suffix"""
    return f"{prefix}{number}{suffix}"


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
    names_root = load_name_map() if rename_prefix else None
    section = name_section(names_root, 'upload') if names_root is not None else None

    print(f"[SMB] 連接 {remote_root}")
    print(f"[SMB] 下載到本機（state 會沿用此路徑）：{local_root}")
    if rename_prefix:
        print(f"[SMB] 改名：{rename_prefix}N（持久編號）")

    remote_files = list_remote_files(
        client, remote_root, config['video_extensions']
    )
    if not remote_files:
        print("[SMB] 遠端資料夾內冇符合格式嘅影片檔案。")
        return {'client': client, 'local_root': local_root, 'items': []}

    print(f"[SMB] 找到 {len(remote_files)} 個影片檔案。")
    items = []
    for index, remote_path in enumerate(remote_files, start=1):
        relative = ntpath.relpath(remote_path, remote_root)
        if rename_prefix:
            source_id = remote_id(settings, relative)
            filename = section['files'].get(source_id)
            if not filename:
                number = section['next_number']
                filename = renamed_filename(
                    rename_prefix, number, ntpath.splitext(relative)[1]
                )
                section['files'][source_id] = filename
                section['next_number'] = number + 1
                save_name_map(names_root)
            local_path = local_root / filename
            described = f"{relative} → {filename}"
        else:
            local_path = local_root.joinpath(*relative.split('\\'))
            described = relative
        try:
            remote_stat = client.stat(remote_path)
        except Exception as error:
            print(f"  [警告] 無法讀取 SMB 檔案資料 {described}: {error}")
            remote_stat = None
        items.append({
            'index': index,
            'total': len(remote_files),
            'relative': relative,
            'remote_path': remote_path,
            'local_path': local_path,
            'described': described,
            'stat': remote_stat,
        })
    return {'client': client, 'local_root': local_root, 'items': items}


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
                 attempts=DEFAULT_ATTEMPTS, rename_prefix='', names=None,
                 save_names=None):
    """Copy matching files under the configured SMB folder into local_folder

    Files that already exist locally with the same size are skipped, so an
    interrupted run continues where it stopped. When rename_prefix is set,
    files are flattened into local_folder and named prefix-N (N assigned once
    per remote file and stored in `names`). Returns download counts.
    """
    client = (client_factory or create_smb_client)(settings)
    remote_root = unc_path(
        settings['server'], settings['share'], settings['folder']
    )
    local_root = Path(local_folder).expanduser()
    local_root.mkdir(parents=True, exist_ok=True)

    print(f"[SMB] 連接 {remote_root}")
    print(f"[SMB] 下載到本機（state 會沿用此路徑）：{local_root}")
    if rename_prefix:
        print(f"[SMB] 改名：{rename_prefix}N（持久編號）")

    remote_files = list_remote_files(client, remote_root, extensions)
    counts = {'downloaded': 0, 'skipped': 0, 'failed': 0}
    if not remote_files:
        print("[SMB] 遠端資料夾內冇符合格式嘅影片檔案。")
        return counts

    print(f"[SMB] 找到 {len(remote_files)} 個影片檔案。")
    for index, remote_path in enumerate(remote_files, start=1):
        relative = ntpath.relpath(remote_path, remote_root)
        if rename_prefix:
            if names is None:
                names = {'next_number': 1, 'files': {}}
            source_id = remote_id(settings, relative)
            filename = names['files'].get(source_id)
            if not filename:
                number = names['next_number']
                filename = renamed_filename(
                    rename_prefix, number, ntpath.splitext(relative)[1]
                )
                names['files'][source_id] = filename
                names['next_number'] = number + 1
                if save_names:
                    save_names(names)
            local_path = local_root / filename
            described = f"{relative} → {filename}"
        else:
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
    """Download SMB sources into root_folder and point the pipeline at it.

    Local sources are returned untouched. SMB sources are downloaded first;
    the SMB originals are never modified or deleted.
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
    rename_prefix = rename_prefix_for(config)
    names_root = load_name_map() if rename_prefix else None
    section = name_section(names_root, kind) if names_root is not None else None

    def save_names(_section):
        save_name_map(names_root)

    try:
        fetch_folder(
            settings, local_root, extensions,
            client_factory=client_factory,
            rename_prefix=rename_prefix,
            names=section,
            save_names=save_names if section is not None else None,
        )
    except Exception as error:
        sys.exit(
            f"[錯誤] 無法由 SMB 下載（{settings.get('server')}/"
            f"{settings.get('share')}）：{error}"
        )

    staged = dict(config)
    staged['root_folder'] = str(local_root.resolve())
    return staged
