# -*- coding: utf-8 -*-
"""
全局配置模块。

负责：
1. 统一定位项目根目录与运行时目录（SQLite 数据库、演示简历目录、上传目录）。
2. 安全读取 DeepSeek 接口配置：优先读取项目 `.env` 中的非空有效值，若为空再回退系统环境变量 `DEEPSEEK_API_KEY`。
"""

import os
from pathlib import Path
from dotenv import dotenv_values

# 项目根目录（当前文件所在目录）
BASE_DIR: Path = Path(__file__).resolve().parent

# 本地演示简历目录与上传临时目录（全部位于项目目录内部）
DEMO_RESUME_DIR: Path = BASE_DIR / "demo_resumes"
UPLOAD_DIR: Path = BASE_DIR / "uploads"

# 常见占位符集合，避免把示例配置误判为真实 API Key
_PLACEHOLDER_KEYS = {
    "",
    "your_deepseek_api_key_here",
    "sk-xxx",
    "sk-your-key-here",
    "changeme",
}


def _read_env_file() -> dict:
    """读取项目根目录 `.env` 文件中的键值对（不存在时返回空字典）。"""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return {}
    return {k: (v or "").strip() for k, v in dotenv_values(str(env_path)).items()}


def get_deepseek_api_key() -> str:
    """
    获取 DeepSeek API Key。

    优先级：
    1. `.env` 文件中填写的非空且非占位符的 `DEEPSEEK_API_KEY`；
    2. 系统环境变量 `DEEPSEEK_API_KEY`。
    """
    env_map = _read_env_file()
    file_key = env_map.get("DEEPSEEK_API_KEY", "").strip()
    if file_key and file_key.lower() not in _PLACEHOLDER_KEYS:
        return file_key

    os_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if os_key and os_key.lower() not in _PLACEHOLDER_KEYS:
        return os_key

    return ""


def has_valid_api_key() -> bool:
    """判断当前是否已配置有效的 DeepSeek API Key。"""
    return bool(get_deepseek_api_key())


def get_deepseek_base_url() -> str:
    """获取 DeepSeek OpenAI 兼容接口地址，默认 https://api.deepseek.com。"""
    env_map = _read_env_file()
    return (
        env_map.get("DEEPSEEK_BASE_URL")
        or os.environ.get("DEEPSEEK_BASE_URL")
        or "https://api.deepseek.com"
    ).strip()


def get_deepseek_model() -> str:
    """获取 DeepSeek 模型名称，默认 deepseek-chat。"""
    env_map = _read_env_file()
    return (
        env_map.get("DEEPSEEK_MODEL")
        or os.environ.get("DEEPSEEK_MODEL")
        or "deepseek-chat"
    ).strip()


def get_sqlite_db_path() -> Path:
    """获取本地 SQLite 数据库绝对路径。"""
    env_map = _read_env_file()
    raw_path = (
        env_map.get("SQLITE_DB_PATH")
        or os.environ.get("SQLITE_DB_PATH")
        or "resume_agent.db"
    ).strip()
    db_path = Path(raw_path)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path
    return db_path


DEEPSEEK_BASE_URL: str = get_deepseek_base_url()
DEEPSEEK_MODEL: str = get_deepseek_model()
DEFAULT_DB_PATH: Path = get_sqlite_db_path()
