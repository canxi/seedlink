"""
文件夹扫描服务模块
"""

import os
import logging
import time
import threading
from typing import List, Tuple
from app.config import config
from app.utils.video import get_video_info, simplify_video_filename
from app.services.hardlink import HardLinkService
from app.services.duplicate_filter import DuplicateFilterService
from app.utils.fs import is_subpath


logger = logging.getLogger(__name__)


class ScannerService:

    _scan_lock = threading.Lock()  # 全局扫描锁，跨实例共享，防止调度与手动扫描并发

    def __init__(self):
        # 每次创建时重新加载配置
        config.reload()
        self.source_folder = config.source_folder
        self.target_folder = config.target_folder
        self.min_duration = config.min_duration
        self.video_extensions = config.video_extensions
        self.scan_delay = config.scan_delay
        self.smart_rename = config.smart_rename
        self.rename_max_length = config.rename_max_length

    def refresh_config(self):
        config.reload()
        self.source_folder = config.source_folder
        self.target_folder = config.target_folder
        self.min_duration = config.min_duration
        self.video_extensions = config.video_extensions
        self.scan_delay = config.scan_delay
        self.smart_rename = config.smart_rename
        self.rename_max_length = config.rename_max_length

    @classmethod
    def is_scanning(cls) -> bool:
        """是否有扫描任务正在运行（供路由层查询）"""
        return cls._scan_lock.locked()

    def is_video_file(self, filename: str) -> bool:
        ext = os.path.splitext(filename)[1].lower()
        return ext in self.video_extensions

    def get_video_files(self, folder: str) -> List[str]:
        video_files = []

        if not os.path.exists(folder):
            logger.warning(f"文件夹不存在: {folder}")
            return video_files

        target_abs = os.path.abspath(self.target_folder)

        for root, _, files in os.walk(folder):
            root_abs = os.path.abspath(root)
            # 按目录分隔符精确判断，避免 /media2 被 /media 前缀误判跳过
            if is_subpath(root_abs, target_abs):
                continue
            for filename in files:
                if self.is_video_file(filename):
                    video_files.append(os.path.join(root, filename))

        return video_files

    def get_relative_path(self, source_path: str) -> str:
        return os.path.relpath(source_path, self.source_folder)

    def get_target_path(self, source_path: str) -> str:
        relative_path = self.get_relative_path(source_path)
        if relative_path == os.pardir or relative_path.startswith(os.pardir + os.sep) or os.path.isabs(relative_path):
            raise ValueError('源文件不在配置的源目录内')
        if self.smart_rename:
            parent_names = []
            parent_path = os.path.dirname(relative_path)
            while parent_path:
                parent_names.append(os.path.basename(parent_path))
                parent_path = os.path.dirname(parent_path)
            # 最多回溯至源目录，不使用源目录以外的路径信息。
            parent_names.append(os.path.basename(os.path.normpath(self.source_folder)))
            result = simplify_video_filename(
                os.path.basename(relative_path), self.rename_max_length, parent_names
            )
            relative_path = os.path.join(os.path.dirname(relative_path), result['filename'])
            if result['changed']:
                logger.info(f"智能精简: {result['original']} -> {result['filename']}")
        return os.path.join(self.target_folder, relative_path)

    def scan_and_create_hardlinks(self) -> Tuple[int, int, List[str], List[str]]:
        self.refresh_config()

        # 全局锁：防止调度扫描与手动扫描并发，获取不到则跳过
        if not self._scan_lock.acquire(blocking=False):
            logger.info('扫描任务已在运行，跳过本次触发')
            return 0, 0, [], ['已有扫描任务在运行，跳过']

        try:
            processed = 0
            created = 0
            errors = []
            skipped = []

            if not os.path.exists(self.source_folder):
                logger.warning(f'源文件夹不存在: {self.source_folder}')
                return processed, created, ['源文件夹不存在'], skipped

            video_files = self.get_video_files(self.source_folder)
            logger.info(f'发现 {len(video_files)} 个视频文件')

            for source_path in video_files:
                try:
                    existing_link = HardLinkService.get_link_by_source(source_path)
                    if existing_link:
                        logger.info(f'跳过(已存在硬链接): {source_path}')
                        skipped.append(f'已存在硬链接: {source_path}')
                        continue

                    video_info = get_video_info(source_path)
                    if video_info['video'] is None and video_info['duration'] == 0:
                        logger.warning(f'跳过(无法获取时长): {source_path}')
                        errors.append(f'无法获取时长: {source_path}')
                        continue
                    duration = video_info['duration']

                    if duration < self.min_duration:
                        logger.info(f'跳过(时长不足 {duration}s < {self.min_duration}s): {source_path}')
                        skipped.append(f'视频时长 {duration}s 小于阈值 {self.min_duration}s: {source_path}')
                        continue

                    file_size = os.path.getsize(source_path)

                    is_duplicate, duplicate_path, file_md5, quick_hash = DuplicateFilterService.check_duplicate_by_md5(
                        source_path, file_size
                    )
                    # 仅在做过全文件 MD5 后休眠，避免每个文件都空等（可配置 SCAN_DELAY）
                    if file_md5 and self.scan_delay > 0:
                        time.sleep(self.scan_delay)

                    if is_duplicate:
                        logger.info(f'跳过(重复文件): {source_path} 与 {duplicate_path}')
                        skipped.append(f'重复文件: {source_path} (与 {duplicate_path} 相同)')
                        continue

                    target_path = self.get_target_path(source_path)

                    success, message = HardLinkService.create_hardlink(
                        source_path=source_path,
                        target_path=target_path,
                        duration=duration,
                        file_size=file_size,
                        md5=file_md5,
                        quick_hash=quick_hash,
                        video_info=video_info,
                        smart_rename=self.smart_rename
                    )

                    if success:
                        created += 1
                    else:
                        errors.append(f'{source_path}: {message}')

                    processed += 1

                except Exception as e:
                    logger.error(f'处理文件失败 {source_path}: {e}')
                    errors.append(f'{source_path}: {str(e)}')

            logger.info(f'扫描完成: 处理 {processed} 个文件，创建 {created} 个硬链接，跳过 {len(skipped)} 个')
            return processed, created, errors, skipped
        finally:
            self._scan_lock.release()
