import os
import logging
from logging.handlers import RotatingFileHandler
from flask import Flask
from sqlalchemy import inspect, text
from app.models import db
from app.config import config

# 模块级缓存，避免重复创建 Flask 实例导致的日志 handler 重复注册和数据库重复初始化
_app_instance = None


def create_app():
    global _app_instance
    if _app_instance is not None:
        return _app_instance

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    template_dir = os.path.join(base_dir, 'templates')
    static_dir = os.path.join(base_dir, 'static')

    app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)

    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'pt-hardlink-manager-secret-key')

    # 使用配置中的数据库路径
    db_uri = config.database_uri
    # 确保数据库目录存在
    if db_uri.startswith('sqlite:///'):
        db_path = db_uri.replace('sqlite:///', '')
        if not os.path.isabs(db_path):
            db_path = os.path.join(base_dir, db_path)
        db_dir = os.path.dirname(db_path)
        print(f"[DEBUG] Database: db_uri={db_uri}, db_path={db_path}, db_dir={db_dir}")
        print(f"[DEBUG] base_dir={base_dir}, exists={os.path.exists(base_dir)}")
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
            print(f"[DEBUG] Created db_dir: {db_dir}")
        if not os.path.exists(db_path):
            open(db_path, 'a').close()
            print(f"[DEBUG] Created db file: {db_path}")

    app.config['SQLALCHEMY_DATABASE_URI'] = db_uri
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    # 日志写入统一数据目录，按大小轮转，避免无限增长
    os.makedirs(config.data_dir, exist_ok=True)
    log_file = os.path.join(config.data_dir, 'seedlink.log')
    file_handler = RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8'
    )
    file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    console_handler = logging.StreamHandler()

    logging.basicConfig(
        level=logging.DEBUG if config.debug else logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[file_handler, console_handler]
    )

    # 初始化日志缓冲区（仅记录业务日志，排除 werkzeug 存取日志）
    from app.utils.log_buffer import get_log_buffer
    handler = get_log_buffer()
    handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    handler.addFilter(lambda record: record.name != 'werkzeug')
    logging.getLogger().addHandler(handler)

    db.init_app(app)

    with app.app_context():
        db.create_all()
        # 兼容已有数据库：quick_hash 是后加的字段，旧库需要补列与索引
        columns = {column['name'] for column in inspect(db.engine).get_columns('hard_links')}
        if 'quick_hash' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text('ALTER TABLE hard_links ADD COLUMN quick_hash VARCHAR(32)'))
                conn.execute(text('CREATE INDEX IF NOT EXISTS ix_hard_links_quick_hash ON hard_links (quick_hash)'))

    from app.routes import bp
    app.register_blueprint(bp)

    _app_instance = app
    return app
