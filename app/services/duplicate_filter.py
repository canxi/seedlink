"""
重复文件过滤服务模块

功能说明：
    先用大小与首尾采样指纹筛选候选，再用 MD5 确认重复文件，
    避免为大视频库中的每个文件都全量读盘。

工作流程：
    1. 每次创建硬链接时存储大小与首尾采样指纹
    2. 扫描新文件时先计算指纹，仅对指纹相同的候选计算全文件 MD5
    3. 如果有相同 MD5 的记录，说明是重复文件，跳过
"""

import os
import logging
from typing import Optional, Dict, List, Tuple
from collections import defaultdict
from app.models import db, HardLink
from app.utils.video import calculate_md5, calculate_quick_hash

logger = logging.getLogger(__name__)


class DuplicateFilterService:

    @staticmethod
    def check_duplicate_by_md5(file_path: str, file_size: int) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        """
        检查文件是否为重复文件

        先按大小与首尾采样指纹筛选候选，只有候选命中时才计算全文件 MD5，
        避免为大视频库中的每个文件都全量读盘。

        Args:
            file_path: 待检查的文件路径
            file_size: 文件大小

        Returns:
            Tuple[bool, Optional[str], Optional[str], Optional[str]]
            - is_duplicate: 是否为重复文件
            - duplicate_path: 重复文件的 source_path（如果有）
            - md5: 计算出的 MD5 值（未做全量计算时为 None）
            - quick_hash: 大小与首尾采样指纹
        """
        quick_hash = calculate_quick_hash(file_path, file_size)
        if not quick_hash:
            logger.warning(f"无法计算快速指纹: {file_path}")
            return False, None, None, None

        candidates = HardLink.query.filter(
            HardLink.file_size == file_size,
            HardLink.is_active == True,
            db.or_(HardLink.quick_hash == quick_hash, HardLink.quick_hash.is_(None))
        ).all()

        matched = []
        for link in candidates:
            # 兼容旧记录：quick_hash 为空时按同样的采样规则回填
            other_quick = link.quick_hash or calculate_quick_hash(link.source_path, link.file_size)
            if not other_quick:
                continue
            if not link.quick_hash:
                link.quick_hash = other_quick
            if other_quick == quick_hash:
                matched.append(link)
        if candidates:
            db.session.commit()

        if not matched:
            return False, None, None, quick_hash

        md5 = calculate_md5(file_path)
        if not md5:
            logger.warning(f"无法计算 MD5: {file_path}")
            return False, None, None, quick_hash

        duplicate_path = None
        for link in matched:
            other_md5 = link.md5 or calculate_md5(link.source_path)
            if not other_md5:
                continue
            if not link.md5:
                link.md5 = other_md5
            if other_md5 == md5:
                duplicate_path = link.source_path
                break
        db.session.commit()

        if duplicate_path:
            logger.info(f"发现重复文件: {file_path} <-> {duplicate_path} (MD5: {md5})")
            return True, duplicate_path, md5, quick_hash

        return False, None, md5, quick_hash

    @staticmethod
    def get_by_md5(md5: str) -> Optional[HardLink]:
        """查询数据库中是否存在相同 MD5 的活跃硬链接"""
        return HardLink.query.filter_by(md5=md5, is_active=True).first()

    @staticmethod
    def get_by_size(file_size: int) -> List[HardLink]:
        """查询数据库中相同大小的活跃硬链接"""
        return HardLink.query.filter_by(
            file_size=file_size,
            is_active=True
        ).all()

    @staticmethod
    def find_duplicates_in_folder(folder: str, video_extensions: List[str]) -> Dict[str, List[str]]:
        """
        扫描文件夹找出所有重复文件

        Args:
            folder: 要扫描的文件夹路径
            video_extensions: 视频文件扩展名列表

        Returns:
            Dict[str, List[str]] - MD5 -> [文件路径列表]
        """
        size_groups: Dict[int, List[str]] = defaultdict(list)

        for root, _, files in os.walk(folder):
            for filename in files:
                ext = os.path.splitext(filename)[1].lower()
                if ext not in video_extensions:
                    continue
                file_path = os.path.join(root, filename)
                try:
                    size = os.path.getsize(file_path)
                    size_groups[size].append(file_path)
                except OSError as e:
                    logger.warning(f"无法获取文件大小 {file_path}: {e}")

        duplicates: Dict[str, List[str]] = {}
        for size, files in size_groups.items():
            if len(files) < 2:
                continue

            for file_path in files:
                md5 = calculate_md5(file_path)
                if not md5:
                    continue

                if md5 in duplicates:
                    duplicates[md5].append(file_path)
                else:
                    duplicates[md5] = [file_path]

        return {k: v for k, v in duplicates.items() if len(v) > 1}
