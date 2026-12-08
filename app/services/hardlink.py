"""
硬链接核心服务模块
"""

import os
import hashlib
import logging
import threading
from pathlib import Path
from typing import Optional, Tuple, List
from app.models import db, HardLink
from app.config import config
from app.services.nfo import NfoService


logger = logging.getLogger(__name__)


class HardLinkService:

    # 精简名称的分配与 NFO 创建保持串行，避免扫描和监控抢占同一标题。
    _rename_lock = threading.Lock()

    @staticmethod
    def create_hardlink(source_path: str, target_path: str, duration: float = 0, file_size: int = 0, md5: str = None, smart_rename: bool = False, quick_hash: str = None, video_info: dict = None) -> Tuple[bool, str]:
        if smart_rename:
            HardLinkService._rename_lock.acquire()
        try:
            src = Path(source_path)
            dest = Path(target_path)

            if not src.exists():
                return False, f"源文件不存在: {source_path}"

            if not smart_rename and os.path.lexists(dest):
                return False, f"目标文件已存在: {target_path}"

            dest.parent.mkdir(parents=True, exist_ok=True)

            logger.info(f"[诊断] 创建硬链接前 - 源: {src}, 目标: {dest}")
            logger.info(f"[诊断] 源文件 stat: {src.stat()}")

            display_title = dest.stem if smart_rename else None
            original_dest = dest
            occupied_stems = {entry.stem.casefold() for entry in dest.parent.iterdir()} if smart_rename else set()
            # 同名时使用稳定的源路径摘要；通过原子创建处理并发冲突，不覆盖文件。
            digest = hashlib.sha256(os.path.normcase(os.path.abspath(source_path)).encode('utf-8')).hexdigest()[:8]
            for attempt in range(100 if smart_rename else 1):
                if attempt:
                    suffix = f' - {digest}' + (f'-{attempt}' if attempt > 1 else '')
                    short_stem = original_dest.stem.encode('utf-8')[:200].decode('utf-8', errors='ignore').rstrip(' .')
                    dest = original_dest.with_name(short_stem + suffix + original_dest.suffix)
                if smart_rename:
                    if os.path.lexists(dest):
                        if dest.is_file() and os.path.samefile(src, dest):
                            return False, f"目标已是此源文件的硬链接: {dest}"
                        continue
                    # 不复用已有 NFO 的名称，避免不同视频共享元数据文件。
                    if dest.stem.casefold() in occupied_stems or os.path.lexists(dest.with_suffix('.nfo')):
                        continue
                try:
                    # 使用 pathlib 创建硬链接
                    dest.hardlink_to(src)
                    break
                except FileExistsError:
                    if not smart_rename:
                        raise
            else:
                return False, '目标名称冲突过多，未创建硬链接'
            target_path = str(dest)
            if dest != original_dest:
                logger.info(f"目标重名，自动追加标识: {original_dest} -> {dest}")

            # 验证硬链接是否有效（检查 inode 是否相同）
            if dest.stat().st_ino != src.stat().st_ino:
                dest.unlink()
                return False, "硬链接创建失败：inode 不匹配"

            # 诊断：列出目标目录内容
            logger.info(f"[诊断] 创建硬链接后 - 目标文件是否存在: {dest.exists()}")
            logger.info(f"[诊断] 目标目录内容: {list(dest.parent.iterdir())}")
            logger.info(f"[诊断] 目标文件 stat: {dest.stat()}")

            link_record = HardLink(
                source_path=source_path,
                link_path=target_path,
                file_size=file_size or src.stat().st_size,
                duration=duration,
                md5=md5,
                quick_hash=quick_hash,
                is_active=True
            )
            db.session.add(link_record)
            db.session.commit()

            # 生成 NFO 元数据文件
            if config.generate_nfo:
                try:
                    nfo_ok, nfo_msg = NfoService.generate_nfo(target_path, display_title=display_title, info=video_info)
                    if not nfo_ok:
                        logger.warning(f"NFO 生成失败: {nfo_msg}")
                except Exception as nfo_err:
                    logger.warning(f"NFO 生成异常: {nfo_err}")

            logger.info(f"成功创建硬链接: {source_path} -> {target_path}")
            return True, "硬链接创建成功"

        except OSError as e:
            db.session.rollback()
            logger.error(f"创建硬链接失败: {e}")
            return False, f"创建硬链接失败: {str(e)}"
        except Exception as e:
            db.session.rollback()
            logger.error(f"创建硬链接时发生错误: {e}")
            return False, f"发生错误: {str(e)}"
        finally:
            if smart_rename:
                HardLinkService._rename_lock.release()

    @staticmethod
    def remove_hardlink(link_id: int, delete_file: bool = True) -> Tuple[bool, str]:
        link_record = HardLink.query.get(link_id)
        if not link_record:
            return False, "硬链接记录不存在"

        try:
            if delete_file and os.path.exists(link_record.link_path):
                os.remove(link_record.link_path)
                logger.info(f"删除硬链接文件: {link_record.link_path}")

            # 删除对应的 NFO 文件
            NfoService.remove_nfo(link_record.link_path)

            link_record.is_active = False
            db.session.commit()
            return True, "硬链接已删除"

        except Exception as e:
            db.session.rollback()
            logger.error(f"删除硬链接失败: {e}")
            return False, f"删除失败: {str(e)}"

    @staticmethod
    def remove_by_source(source_path: str, delete_source: bool = False) -> Tuple[bool, str]:
        links = HardLink.query.filter_by(source_path=source_path, is_active=True).all()
        if not links:
            return False, "没有找到相关的硬链接"

        deleted_count = 0
        errors = []

        for link in links:
            try:
                if os.path.exists(link.link_path):
                    os.remove(link.link_path)
                    logger.info(f"删除硬链接文件: {link.link_path}")
                    deleted_count += 1
                # 删除对应的 NFO 文件
                NfoService.remove_nfo(link.link_path)
                link.is_active = False
            except Exception as e:
                errors.append(f"{link.link_path}: {str(e)}")

        if delete_source and os.path.exists(source_path):
            try:
                os.remove(source_path)
                logger.info(f"删除源文件: {source_path}")
            except Exception as e:
                errors.append(f"源文件 {source_path}: {str(e)}")

        db.session.commit()

        if errors:
            return False, f"部分删除失败: {'; '.join(errors)}"
        return True, f"成功删除 {deleted_count} 个硬链接"

    @staticmethod
    def get_link_by_source(source_path: str) -> Optional[HardLink]:
        return HardLink.query.filter_by(source_path=source_path, is_active=True).first()

    @staticmethod
    def get_all_links(search: str = None, include_inactive: bool = False) -> list:
        query = HardLink.query

        if not include_inactive:
            query = query.filter_by(is_active=True)

        if search:
            query = query.filter(
                db.or_(
                    HardLink.source_path.contains(search),
                    HardLink.link_path.contains(search)
                )
            )

        return query.order_by(HardLink.created_at.desc()).all()

    @staticmethod
    def cleanup_invalid_links() -> int:
        links = HardLink.query.filter_by(is_active=True).all()
        cleaned = 0

        for link in links:
            if not os.path.exists(link.link_path):
                link.is_active = False
                cleaned += 1
                logger.info(f"标记无效链接为非活跃: {link.link_path}")

        db.session.commit()
        return cleaned

    @staticmethod
    def cleanup_deleted_sources() -> Tuple[int, int, List[str]]:
        """
        扫描所有活跃的硬链接记录,清理源文件已被删除的记录:
        - 若 source_path 不存在于磁盘,则删除对应的 link_path 硬链接文件
        - 将这些记录标记为 is_active=False
        这是 watcher.on_deleted() 反应式清理的补充安全网,用于处理
        应用离线、watchdog 漏检或外部删除等情况。
        清理完成后会同步回收目标目录中源目录已不存在的空目录。
        Returns:
            (checked, cleaned, errors): 检查总数,清理总数,错误信息列表
        """
        links = HardLink.query.filter_by(is_active=True).all()
        checked = len(links)
        cleaned = 0
        errors = []

        for link in links:
            # 仅当源文件已不存在时才清理(源文件被删除的情况)
            if not os.path.exists(link.source_path):
                try:
                    if os.path.exists(link.link_path):
                        os.remove(link.link_path)
                        logger.info(f"清理已删除源文件的硬链接: {link.link_path}")
                    # 清理对应的 NFO 文件
                    NfoService.remove_nfo(link.link_path)
                    link.is_active = False
                    cleaned += 1
                    logger.info(f"标记非活跃(源文件已删除): {link.source_path}")
                except Exception as e:
                    errors.append(f"{link.link_path}: {str(e)}")
                    logger.error(f"清理记录失败 {link.source_path}: {e}")

        db.session.commit()
        logger.info(f"源文件清理扫描完成: 检查 {checked} 条,清理 {cleaned} 条,错误 {len(errors)} 条")

        # 源文件清理后同步回收目标目录中的空镜像目录
        removed, dir_errors = HardLinkService.cleanup_empty_target_dirs()
        if removed:
            logger.info(f"空目标目录回收完成: 删除 {removed} 个")
        errors.extend(dir_errors)

        return checked, cleaned, errors

    @staticmethod
    def cleanup_empty_target_dirs() -> Tuple[int, List[str]]:
        """
        回收目标目录中已无对应源目录的空目录（自底向上，镜像结构对齐源目录）。

        仅删除同时满足以下条件的目录，避免误删媒体库内容：
        - 位于配置的目标目录内（不含目标目录本身）
        - 目录已完全为空（使用 os.rmdir，非空目录删除失败自动保留）
        - 对应的源目录已不存在

        Returns:
            (removed, errors): 回收目录数, 错误信息列表
        """
        removed = 0
        errors: List[str] = []
        target_root = os.path.abspath(config.target_folder)
        source_root = os.path.abspath(config.source_folder)

        if not os.path.isdir(target_root):
            return removed, errors
        # 源与目标跨卷时无法建立硬链接，也不做镜像回收，避免 relpath 跨盘异常
        if os.path.splitdrive(target_root)[0].lower() != os.path.splitdrive(source_root)[0].lower():
            logger.warning("源目录与目标目录不在同一磁盘卷，跳过空目标目录回收")
            return removed, errors

        # topdown=False 先遍历子目录，父目录清空后可在同一轮继续回收
        for root, _, _ in os.walk(target_root, topdown=False):
            root_abs = os.path.abspath(root)
            if os.path.normcase(root_abs) == os.path.normcase(target_root):
                continue  # 目标根目录本身不回收
            source_mirror = os.path.join(source_root, os.path.relpath(root_abs, target_root))
            if os.path.exists(source_mirror):
                continue
            try:
                os.rmdir(root_abs)
                removed += 1
                logger.info(f"回收空目标目录: {root_abs}")
            except OSError:
                pass  # 目录非空（可能含用户自留文件）或已被并发删除，保留

        return removed, errors
