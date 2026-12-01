"""Command-line flow: scan, upload and clean up."""
import sys
from pathlib import Path

from googleapiclient.errors import HttpError

from .config import load_upload_config
from .cuts import (
    CUT_DESCRIPTION_TEMPLATE,
    apply_entry_settings,
    build_cut_description,
    cuts_for_state,
    get_job_cuts,
    load_cut_config,
    normalise_cuts,
    print_old_video_links,
)
from .ffmpeg import remove_cached_conversion
from .files import (
    build_upload_jobs, natural_sort_key, remove_local_file, scan_video_files,
    total_file_size,
)
from .golden import mark_golden_jobs
from .pipeline import (
    cleanup_plan_cache,
    media_parts_for_plan,
    prepare_source,
    should_remove_sources,
)
from .rename import (
    apply_source_rename, order_jobs_by_rename_number, plan_source_renames,
)
from .smb import download_item, plan_smb_uploads, rename_remote_item
from .state import (
    format_bytes, get_entry, is_same_source, load_convert_state,
    load_upload_state, refresh_entry, save_convert_state,
    save_upload_state,
)
from .youtube_api import (
    add_video_to_playlist,
    get_authenticated_service,
    get_or_create_playlist,
    is_quota_exceeded,
    upload_video,
)


def _ensure_unique_job_keys(jobs, cuts_map):
    """Refuse ambiguous cuts_config.json matches when two jobs share the same title"""
    seen = {}
    for job in jobs:
        title = job["title"]
        if title in seen and title in cuts_map:
            sys.exit(
                f"[錯誤] 兩個影片項目共用同一個 cuts_config.json key \"{title}\"：\n"
                f"        - {seen[title]['display_name']}\n"
                f"        - {job['display_name']}\n"
                "        請重新命名其中一個資料夾／檔案。"
            )
        seen.setdefault(title, job)


def _stored_cuts(entry):
    """Normalised cuts recorded on an upload entry, or None when unreadable"""
    try:
        return normalise_cuts(entry.get("cuts") or [])
    except (TypeError, ValueError):
        return None


def _source_matches_remote(entry, item):
    """Whether the recorded upload source matches the remote file stat"""
    remote_stat = item.get("stat")
    if remote_stat is None or entry.get("size") != remote_stat.st_size:
        return False
    try:
        mtime = float(entry.get("mtime", 0))
    except (TypeError, ValueError):
        return False
    return abs(mtime - remote_stat.st_mtime) < 0.001


def _add_to_playlist_if_needed(youtube, playlist_id, entry, state):
    """Add the uploaded video to the playlist when it is still missing"""
    if not entry.get("video_id") or not playlist_id:
        return
    if entry.get("playlist_added"):
        return
    add_video_to_playlist(youtube, playlist_id, entry["video_id"])
    entry["playlist_added"] = True
    save_upload_state(state)


def _remove_local_sources(files, entry, config, state):
    """Remove local copies after a successful upload and record the cleanup"""
    all_removed = True
    for source_file in files:
        if not source_file.exists():
            continue
        try:
            remove_local_file(source_file, config["remove_local_permanent"])
        except Exception as error:
            print(f"  [警告] 無法移除本機檔案 {source_file.name}: {error}")
            all_removed = False
    if all_removed:
        entry["local_removed"] = True
        save_upload_state(state)


def _record_entry_names(entry, source_name, renamed_name):
    """Store the original and current filenames on an upload entry"""
    changed = False
    if source_name and not entry.get("source_name"):
        entry["source_name"] = source_name
        changed = True
    if renamed_name and entry.get("renamed_name") != renamed_name:
        entry["renamed_name"] = renamed_name
        changed = True
    return changed


def _backfill_entry_names(state, rename_plan):
    """Add original/renamed names to entries that predate the fields"""
    originals = {
        item['new_name']: item['old_path'].name
        for item in rename_plan.get('items') or []
    }
    changed = False
    for key, entry in state.items():
        name = Path(key).name
        if 'renamed_name' not in entry:
            entry['renamed_name'] = name
            changed = True
        if 'source_name' not in entry and name in originals:
            entry['source_name'] = originals[name]
            changed = True
    return changed


def _migrate_state_entries(state, renames, jobs, source):
    """Move upload entries onto renamed paths without losing progress"""
    changed = False
    for old, new in renames.items():
        if old in state and new not in state:
            state[new] = state.pop(old)
            state[new]['renamed_name'] = Path(new).name
            changed = True

        old_name = Path(old).name
        try:
            stat = Path(new).stat()
        except OSError:
            stat = None
        if stat is None:
            continue
        for key in list(state):
            if key == new or key not in state:
                continue
            entry = state[key]
            if entry.get("source_name") != old_name:
                continue
            try:
                mtime = float(entry.get("mtime", 0))
            except (TypeError, ValueError):
                continue
            if entry.get("size") != stat.st_size:
                continue
            if abs(mtime - stat.st_mtime) >= 0.001:
                continue
            state[new] = state.pop(key)
            state[new]['renamed_name'] = Path(new).name
            changed = True
            break

    if source != "mount":
        return changed

    targets = {}
    for job in jobs:
        path = job["files"][0].resolve()
        targets.setdefault(path.name, []).append(path)
    for key in list(state):
        candidates = targets.get(Path(key).name)
        if not candidates or len(candidates) != 1:
            continue
        target = candidates[0]
        target_key = str(target)
        if target_key == key or target_key in state:
            continue
        entry = state[key]
        try:
            stat = target.stat()
            mtime = float(entry.get("mtime", 0))
        except (OSError, TypeError, ValueError):
            continue
        if entry.get("size") != stat.st_size:
            continue
        if abs(mtime - stat.st_mtime) >= 0.001:
            continue
        state[target_key] = state.pop(key)
        state[target_key]['renamed_name'] = target.name
        changed = True
    return changed


def _migrate_convert_entries(convert_state, renames):
    """Move golden-source records onto renamed files"""
    changed = False
    for old, new in renames.items():
        if old in convert_state and new not in convert_state:
            convert_state[new] = convert_state.pop(old)
            changed = True
    return changed


def main(config=None):
    if config is None:
        config = load_upload_config()
    chunk_bytes = config["chunk_size_mb"] * 1024 * 1024
    if chunk_bytes % (256 * 1024) != 0:
        sys.exit("[錯誤] chunk_size_mb 換算後必須是 256KB 的整數倍。")

    if config.get("source", "local") == "mount":
        mount_root = Path(config["root_folder"]).expanduser()
        config = dict(config)
        config["root_folder"] = str(mount_root)
        if config.get("remove_local_after_upload"):
            print(
                "[提示] mount 模式唔會刪除已掛載嘅原檔，"
                "已忽略 remove_local_after_upload。"
            )
        config["remove_local_after_upload"] = False
        print(
            f"[Mount] 直接讀取已掛載 SMB：{mount_root}"
            "（唔會刪除來源檔案）"
        )

    smb_items = {}
    smb_client = None
    if config.get("source", "local") == "smb":
        try:
            smb_plan = plan_smb_uploads(config)
        except Exception as error:
            settings = config.get("smb", {})
            sys.exit(
                f"[錯誤] 無法由 SMB 下載（{settings.get('server')}/"
                f"{settings.get('share')}）：{error}"
            )
        smb_client = smb_plan["client"]
        config = dict(config)
        config["root_folder"] = str(smb_plan["local_root"])
        for item in smb_plan["items"]:
            smb_items[str(item["local_path"].resolve())] = item

    video_files = scan_video_files(config["root_folder"], config["video_extensions"])
    known = {str(path.resolve()) for path in video_files}
    for item in smb_items.values():
        remote_copy = item["local_path"]
        key = str(remote_copy.resolve())
        if key not in known:
            video_files.append(remote_copy)
            known.add(key)
    video_files.sort(key=natural_sort_key)
    jobs = build_upload_jobs(video_files, set(), combine=False)
    if not jobs:
        print(f"[提示] 在 {config['root_folder']} 內找不到相容的影片檔案。")
        return

    print(
        f"[掃描完成] 共找到 {len(video_files)} 個影片檔案，"
        f"合併為 {len(jobs)} 個上傳項目。"
    )

    source = config.get("source", "local")
    if source in ("local", "mount", "smb"):
        jobs = order_jobs_by_rename_number(jobs, config)
    rename_plan = {'items': []}
    rename_items = {}
    if source in ("local", "mount"):
        rename_plan = plan_source_renames(jobs, config)
        rename_items = {
            id(item['job']): item for item in rename_plan['items']
        }

    state = load_upload_state()
    convert_state = load_convert_state()
    if rename_items and _backfill_entry_names(state, rename_plan):
        save_upload_state(state)
    cut_settings, cuts_map = load_cut_config()
    mark_golden_jobs(jobs, convert_state)
    _ensure_unique_job_keys(jobs, cuts_map)
    used_cut_keys = set()
    for job in jobs:
        get_job_cuts(cuts_map, job, used_cut_keys)
    unused_cut_keys = sorted(set(cuts_map) - used_cut_keys)
    if unused_cut_keys:
        print(f"[警告] cuts_config.json 有未匹配任何影片嘅 key：{', '.join(unused_cut_keys)}")
    youtube = get_authenticated_service()

    # Get or create the playlist ID
    playlist_id = None
    if config["playlist_name"]:
        try:
            playlist_id = get_or_create_playlist(
                youtube,
                config["playlist_name"],
                config["privacy_status"]
            )
        except HttpError as e:
            print(f"[API 錯誤] 無法準備播放清單: {e}")
            if is_quota_exceeded(e):
                print("  [停止] 已超出 YouTube API 配額，請稍後再執行（進度已儲存）。")
                return
            raise

    # Upload each video and add it to the playlist
    for idx, job in enumerate(jobs, start=1):
        print(f"\n處理第 [{idx}/{len(jobs)}] 部影片...")
        try:
            rename_item = rename_items.get(id(job))
            if rename_item is not None:
                renamed = apply_source_rename(rename_plan, rename_item)
                if _migrate_state_entries(state, renamed, jobs, source):
                    save_upload_state(state)
                if renamed and _migrate_convert_entries(
                    convert_state, renamed
                ):
                    save_convert_state(convert_state)

            job_key = str(job["files"][0].resolve())
            item = smb_items.get(job_key)
            if item is not None and item.get("rename_remote"):
                try:
                    rename_remote_item(item, smb_client)
                except Exception as error:
                    print(
                        f"  [警告] 無法改 SMB 檔名 {item['described']}: "
                        f"{error}，跳過此影片"
                    )
                    continue
            entry = state.get(job_key)
            cuts = get_job_cuts(cuts_map, job)
            original_name = (
                rename_item['old_path'].name if rename_item is not None
                else None
            )
            if original_name is None:
                if item is not None:
                    original_name = (
                        item.get('original_relative', item['relative'])
                        .replace('\\', '/')
                        .rsplit('/', 1)[-1]
                    )
                else:
                    original_name = job["files"][0].name

            if item is not None and entry and entry.get("video_id"):
                stored = _stored_cuts(entry)
                cuts_match = stored is not None and (
                    not cuts or stored == cuts
                )
                if cuts_match and _source_matches_remote(entry, item):
                    if "cuts" not in entry:
                        entry["cuts"] = cuts_for_state(cuts)
                        save_upload_state(state)
                    elif not cuts and stored:
                        entry["cuts"] = []
                        save_upload_state(state)
                    if _record_entry_names(
                        entry, original_name, item['local_path'].name
                    ):
                        save_upload_state(state)
                    print(
                        f"[略過] 已上傳過：{job['display_name']} "
                        f"({format_bytes(item['stat'].st_size)})"
                    )
                    _add_to_playlist_if_needed(
                        youtube, playlist_id, entry, state
                    )
                    if (
                        not job.get("golden")
                        and not entry.get("local_removed")
                    ):
                        _remove_local_sources(
                            job["files"], entry, config, state
                        )
                    continue

            if item is not None:
                try:
                    download_item(item, smb_client)
                except Exception as error:
                    print(
                        f"  [警告] SMB 下載失敗 {item['described']}: {error}"
                    )
                    continue

            plan = prepare_source(job, convert_state, config)
            files = plan.files
            key = plan.key
            entry = state.get(key)
            cuts = get_job_cuts(cuts_map, job)
            stored_cuts = entry.get("cuts") if entry else None
            try:
                stored_cuts_norm = normalise_cuts(stored_cuts or [])
            except (TypeError, ValueError):
                stored_cuts_norm = []
            cuts_added_or_changed = bool(cuts) and cuts != stored_cuts_norm
            cuts_removed = not cuts and bool(stored_cuts_norm)
            completed = bool(entry) and bool(entry.get("video_id"))

            if entry is None:
                entry = get_entry(state, files[0])
                refresh_entry(entry, files)
                apply_entry_settings(entry, cuts)
                save_upload_state(state)
            elif not is_same_source(entry, files):
                print(f"[變更] 檔案已修改，重新處理：{job['display_name']}")
                print_old_video_links(entry)
                remove_cached_conversion(
                    files, stored_cuts_norm,
                    encoder=cut_settings["cut_encoder"],
                    quality=cut_settings["cut_quality"],
                )
                refresh_entry(entry, files)
                apply_entry_settings(entry, cuts)
                save_upload_state(state)
            elif cuts_added_or_changed:
                print(f"[變更] 剪接範圍已更新，重新處理：{job['display_name']}")
                print_old_video_links(entry)
                remove_cached_conversion(
                    files, stored_cuts_norm,
                    encoder=cut_settings["cut_encoder"],
                    quality=cut_settings["cut_quality"],
                )
                refresh_entry(entry, files)
                apply_entry_settings(entry, cuts)
                save_upload_state(state)
            elif cuts_removed:
                if not completed:
                    print(
                        "  [錯誤] 此影片之前有剪接清單，但 cuts_config.json 已移除相關 key；"
                        "為安全起見唔會自動上傳未剪版本。\n"
                        "        如確定要上傳未剪版本，請先刪除 upload_state.json 內該 entry。"
                    )
                    continue
                entry["cuts"] = []
                save_upload_state(state)
            else:
                if "cuts" not in entry:
                    entry["cuts"] = cuts_for_state(cuts)
                    save_upload_state(state)

            if _record_entry_names(entry, original_name, files[0].name):
                save_upload_state(state)

            all_done = bool(entry.get("video_id"))

            if all_done:
                print(
                    f"[略過] 已上傳過：{job['display_name']} "
                    f"({format_bytes(total_file_size(files))})"
                )
            else:
                media_parts = media_parts_for_plan(
                    plan, cuts,
                    cut_settings["cut_encoder"], cut_settings["cut_quality"],
                )
                media_path = media_parts[0]
                title = job["title"]
                display_name = title
                if job["convert"] or plan.golden:
                    display_name += "（已轉檔為 MP4）"
                description = build_cut_description(
                    CUT_DESCRIPTION_TEMPLATE, cuts
                )
                upload_video(
                    youtube, media_path, title, display_name,
                    config, entry, state, description=description
                )

            # Add the uploaded video to the playlist (fills in missing on rerun)
            _add_to_playlist_if_needed(youtube, playlist_id, entry, state)

            all_done = bool(entry.get("video_id"))
            if all_done:
                cleanup_plan_cache(
                    plan, cuts,
                    cut_settings["cut_encoder"], cut_settings["cut_quality"],
                )

            # Remove local files only after the upload succeeds. SMB staging
            # copies are always removed so a streamed run never needs space
            # for more than the current video.
            remove_local = should_remove_sources(plan, config) or (
                item is not None and not plan.golden
            )
            if (
                all_done
                and remove_local
                and not entry.get("local_removed")
            ):
                _remove_local_sources(files, entry, config, state)
        except KeyboardInterrupt:
            print("\n\n[已中斷] 進度已儲存，下次執行會自動續傳。")
            return
        except HttpError as e:
            print(f"  [API 錯誤] 無法上傳 {job['display_name']}: {e}")
            # Stop trying as soon as quota or an upload limit is exhausted
            if is_quota_exceeded(e):
                print("  [停止] 已超出 YouTube API 配額，請稍後再執行（進度已儲存）。")
                return
        except Exception as e:
            print(f"  [例外錯誤] {job['display_name']}: {e}")
