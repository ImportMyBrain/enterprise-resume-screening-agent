# -*- coding: utf-8 -*-
"""
SQLite 数据库管理与两级去重模块。

功能说明：
1. 使用 Python 内置 sqlite3 实现零配置本地运行（字段设计与 schema.sql MySQL DDL 保持一致）。
2. 实现两级防重复投递校验：
   - 一级去重：文件 SHA-256 哈希精确比对（拦截相同文件重复上传）；
   - 二级去重：规范化手机号 / 邮箱比对（拦截同一候选人更换文件格式或微调内容后的重复投递）。
3. 管理岗位、候选人、评估记录及 HR 人工复核状态。
"""

import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import DEFAULT_DB_PATH
from models import (
    CandidateProfile,
    CandidateResponse,
    DeduplicationCheckResult,
    EvaluationResult,
    HRReviewUpdateRequest,
    HardFunnelResult,
    JobRequirement,
    JobResponse,
    SkillEvidenceItem,
)


def compute_file_hash(content: bytes) -> str:
    """计算简历二进制内容的 SHA-256 哈希值（用于一级去重）。"""
    return hashlib.sha256(content).hexdigest()


def normalize_phone(phone: Optional[str]) -> Optional[str]:
    """
    规范化手机号（去除空格、横线及 +86/86 前缀），便于二级唯一性校验。
    """
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("1"):
        return digits
    return digits if digits else None


def normalize_email(email: Optional[str]) -> Optional[str]:
    """规范化邮箱（去除首尾空白并转为小写）。"""
    if not email:
        return None
    cleaned = email.strip().lower()
    return cleaned if cleaned else None


def _now_str() -> str:
    """返回标准本地时间字符串（YYYY-MM-DD HH:MM:SS）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class DatabaseManager:
    """本地 SQLite 数据访问与两级去重管理器。"""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _get_conn(self) -> sqlite3.Connection:
        """创建并配置 sqlite3 连接（开启外键约束与字典行映射）。"""
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_db(self) -> None:
        """初始化 SQLite 表结构（jobs / candidates / evaluations）。"""
        with self._get_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '技术部',
                    raw_jd TEXT NOT NULL,
                    structured_requirements TEXT NOT NULL,
                    min_education TEXT NOT NULL DEFAULT '本科',
                    required_skills TEXT NOT NULL,
                    max_arrival_days INTEGER NOT NULL DEFAULT 30,
                    skill_weight REAL NOT NULL DEFAULT 0.45,
                    project_weight REAL NOT NULL DEFAULT 0.55,
                    status TEXT NOT NULL DEFAULT '招聘中',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone_normalized TEXT UNIQUE,
                    email_normalized TEXT UNIQUE,
                    education TEXT NOT NULL DEFAULT '未知',
                    school TEXT NOT NULL DEFAULT '',
                    major TEXT NOT NULL DEFAULT '',
                    arrival_time_text TEXT NOT NULL DEFAULT '',
                    arrival_days INTEGER,
                    source_filename TEXT NOT NULL,
                    file_type TEXT NOT NULL,
                    file_hash TEXT NOT NULL UNIQUE,
                    raw_text TEXT NOT NULL,
                    structured_profile TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS evaluations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    candidate_id INTEGER NOT NULL,
                    funnel_passed INTEGER NOT NULL,
                    funnel_reasons TEXT NOT NULL,
                    llm_mode TEXT NOT NULL,
                    skill_match_score REAL NOT NULL DEFAULT 0.0,
                    project_match_score REAL NOT NULL DEFAULT 0.0,
                    total_score REAL NOT NULL DEFAULT 0.0,
                    skill_verifications TEXT NOT NULL,
                    has_red_flag INTEGER NOT NULL DEFAULT 0,
                    red_flag_items TEXT NOT NULL,
                    score_rationale TEXT NOT NULL,
                    recommendation_tier TEXT NOT NULL,
                    hr_review_status TEXT NOT NULL DEFAULT '无需复核',
                    hr_reviewer TEXT,
                    hr_review_notes TEXT,
                    hr_reviewed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (job_id, candidate_id),
                    FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE CASCADE,
                    FOREIGN KEY (candidate_id) REFERENCES candidates (id) ON DELETE CASCADE
                );
                """
            )

    def reset_db(self) -> None:
        """清空并重建所有数据表（供一键演示脚本初始化干净环境）。"""
        with self._get_conn() as conn:
            conn.executescript(
                """
                DROP TABLE IF EXISTS evaluations;
                DROP TABLE IF EXISTS candidates;
                DROP TABLE IF EXISTS jobs;
                """
            )
        self.init_db()

    # ------------------------------------------------------------------
    # 两级去重校验
    # ------------------------------------------------------------------
    def check_level1_file_hash(self, file_hash: str) -> DeduplicationCheckResult:
        """
        一级去重：按文件 SHA-256 哈希精确查重。
        若文件完全一致，无需重复解析即可直接拦截。
        """
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT id, name, source_filename FROM candidates WHERE file_hash = ?",
                (file_hash,),
            ).fetchone()
        if row:
            return DeduplicationCheckResult(
                is_duplicate=True,
                duplicate_level="file_hash",
                matched_field="file_hash",
                existing_candidate_id=row["id"],
                existing_candidate_name=row["name"],
                message=(
                    f"命中一级去重（文件哈希完全一致）：与已有候选人「{row['name']}」"
                    f"（ID={row['id']}，原文件={row['source_filename']}）重复，已拦截。"
                ),
            )
        return DeduplicationCheckResult(
            is_duplicate=False,
            message="一级文件哈希去重校验通过。",
        )

    def check_level2_contact_identity(
        self, phone: Optional[str], email: Optional[str]
    ) -> DeduplicationCheckResult:
        """
        二级去重：按规范化手机号或邮箱查重。
        用于拦截同一候选人更换文件格式（如 .docx 改 .md）或微调内容后的重复投递。
        """
        norm_phone = normalize_phone(phone)
        norm_email = normalize_email(email)

        with self._get_conn() as conn:
            if norm_phone:
                row = conn.execute(
                    "SELECT id, name, phone_normalized FROM candidates WHERE phone_normalized = ?",
                    (norm_phone,),
                ).fetchone()
                if row:
                    return DeduplicationCheckResult(
                        is_duplicate=True,
                        duplicate_level="contact_identity",
                        matched_field="phone",
                        existing_candidate_id=row["id"],
                        existing_candidate_name=row["name"],
                        message=(
                            f"命中二级去重（手机号唯一性冲突）：手机号 {norm_phone} 已绑定候选人"
                            f"「{row['name']}」（ID={row['id']}），已拦截重复入库。"
                        ),
                    )
            if norm_email:
                row = conn.execute(
                    "SELECT id, name, email_normalized FROM candidates WHERE email_normalized = ?",
                    (norm_email,),
                ).fetchone()
                if row:
                    return DeduplicationCheckResult(
                        is_duplicate=True,
                        duplicate_level="contact_identity",
                        matched_field="email",
                        existing_candidate_id=row["id"],
                        existing_candidate_name=row["name"],
                        message=(
                            f"命中二级去重（邮箱唯一性冲突）：邮箱 {norm_email} 已绑定候选人"
                            f"「{row['name']}」（ID={row['id']}），已拦截重复入库。"
                        ),
                    )

        return DeduplicationCheckResult(
            is_duplicate=False,
            message="二级手机号/邮箱唯一性校验通过。",
        )

    # ------------------------------------------------------------------
    # 岗位 CRUD
    # ------------------------------------------------------------------
    def create_job(
        self, raw_jd: str, req: JobRequirement, status: str = "招聘中"
    ) -> JobResponse:
        """持久化结构化岗位需求。"""
        now = _now_str()
        req_json = req.model_dump_json()
        skills_json = json.dumps(req.required_skills, ensure_ascii=False)
        with self._get_conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO jobs (
                    title, department, raw_jd, structured_requirements,
                    min_education, required_skills, max_arrival_days,
                    skill_weight, project_weight, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req.title,
                    req.department,
                    raw_jd,
                    req_json,
                    req.min_education,
                    skills_json,
                    req.max_arrival_days,
                    req.skill_weight,
                    req.project_weight,
                    status,
                    now,
                    now,
                ),
            )
            job_id = int(cursor.lastrowid)
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: int) -> Optional[JobResponse]:
        """根据岗位 ID 查询岗位详情。"""
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return None
        return JobResponse(
            id=row["id"],
            title=row["title"],
            department=row["department"],
            raw_jd=row["raw_jd"],
            structured_requirements=JobRequirement.model_validate_json(
                row["structured_requirements"]
            ),
            status=row["status"],
            created_at=row["created_at"],
        )

    def list_jobs(self) -> List[JobResponse]:
        """列出全部岗位（按创建时间倒序）。"""
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
        return [
            JobResponse(
                id=row["id"],
                title=row["title"],
                department=row["department"],
                raw_jd=row["raw_jd"],
                structured_requirements=JobRequirement.model_validate_json(
                    row["structured_requirements"]
                ),
                status=row["status"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 候选人 CRUD
    # ------------------------------------------------------------------
    def create_candidate(
        self,
        profile: CandidateProfile,
        source_filename: str,
        file_type: str,
        file_hash: str,
        raw_text: str,
    ) -> CandidateResponse:
        """将解析并结构化后的候选人写入数据库。"""
        now = _now_str()
        norm_phone = normalize_phone(profile.phone)
        norm_email = normalize_email(profile.email)
        profile_json = profile.model_dump_json()

        with self._get_conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO candidates (
                    name, phone_normalized, email_normalized, education,
                    school, major, arrival_time_text, arrival_days,
                    source_filename, file_type, file_hash, raw_text,
                    structured_profile, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.name,
                    norm_phone,
                    norm_email,
                    profile.education,
                    profile.school,
                    profile.major,
                    profile.arrival_time_text,
                    profile.arrival_days,
                    source_filename,
                    file_type,
                    file_hash,
                    raw_text,
                    profile_json,
                    now,
                    now,
                ),
            )
            candidate_id = int(cursor.lastrowid)
        return self.get_candidate(candidate_id)  # type: ignore[return-value]

    def get_candidate(self, candidate_id: int) -> Optional[CandidateResponse]:
        """根据 ID 查询候选人信息。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
        if not row:
            return None
        return self._row_to_candidate(row)

    def list_candidates(self) -> List[CandidateResponse]:
        """查询全部候选人列表。"""
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM candidates ORDER BY id DESC").fetchall()
        return [self._row_to_candidate(row) for row in rows]

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> CandidateResponse:
        return CandidateResponse(
            id=row["id"],
            name=row["name"],
            phone_normalized=row["phone_normalized"],
            email_normalized=row["email_normalized"],
            education=row["education"],
            school=row["school"],
            major=row["major"],
            arrival_time_text=row["arrival_time_text"],
            arrival_days=row["arrival_days"],
            source_filename=row["source_filename"],
            file_type=row["file_type"],
            file_hash=row["file_hash"],
            structured_profile=CandidateProfile.model_validate_json(
                row["structured_profile"]
            ),
            created_at=row["created_at"],
        )

    # ------------------------------------------------------------------
    # 评估记录与 HR 人工复核 CRUD
    # ------------------------------------------------------------------
    def create_evaluation(
        self,
        job_id: int,
        candidate_id: int,
        funnel_result: HardFunnelResult,
        llm_mode: str,
        skill_match_score: float,
        project_match_score: float,
        total_score: float,
        skill_verifications: List[SkillEvidenceItem],
        has_red_flag: bool,
        red_flag_items: List[str],
        score_rationale: str,
        recommendation_tier: str,
        hr_review_status: str,
    ) -> EvaluationResult:
        """保存一条完整人岗匹配评估结果。"""
        now = _now_str()
        funnel_json = funnel_result.model_dump_json()
        verif_json = json.dumps(
            [item.model_dump() for item in skill_verifications], ensure_ascii=False
        )
        red_flags_json = json.dumps(red_flag_items, ensure_ascii=False)

        with self._get_conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO evaluations (
                    job_id, candidate_id, funnel_passed, funnel_reasons,
                    llm_mode, skill_match_score, project_match_score, total_score,
                    skill_verifications, has_red_flag, red_flag_items,
                    score_rationale, recommendation_tier, hr_review_status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    candidate_id,
                    1 if funnel_result.passed else 0,
                    funnel_json,
                    llm_mode,
                    round(skill_match_score, 2),
                    round(project_match_score, 2),
                    round(total_score, 2),
                    verif_json,
                    1 if has_red_flag else 0,
                    red_flags_json,
                    score_rationale,
                    recommendation_tier,
                    hr_review_status,
                    now,
                    now,
                ),
            )
            eval_id = int(cursor.lastrowid)
        return self.get_evaluation(eval_id)  # type: ignore[return-value]

    def get_evaluation(self, evaluation_id: int) -> Optional[EvaluationResult]:
        """根据评估记录 ID 获取完整评估详情。"""
        with self._get_conn() as conn:
            row = conn.execute(
                """
                SELECT e.*, c.name AS candidate_name
                FROM evaluations e
                JOIN candidates c ON e.candidate_id = c.id
                WHERE e.id = ?
                """,
                (evaluation_id,),
            ).fetchone()
        if not row:
            return None
        return self._row_to_evaluation(row)

    def list_evaluations(
        self,
        job_id: Optional[int] = None,
        recommendation_tier: Optional[str] = None,
        hr_review_status: Optional[str] = None,
        has_red_flag: Optional[bool] = None,
    ) -> List[EvaluationResult]:
        """按条件筛选评估记录列表。"""
        clauses: List[str] = []
        params: List[Any] = []
        if job_id is not None:
            clauses.append("e.job_id = ?")
            params.append(job_id)
        if recommendation_tier is not None:
            clauses.append("e.recommendation_tier = ?")
            params.append(recommendation_tier)
        if hr_review_status is not None:
            clauses.append("e.hr_review_status = ?")
            params.append(hr_review_status)
        if has_red_flag is not None:
            clauses.append("e.has_red_flag = ?")
            params.append(1 if has_red_flag else 0)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT e.*, c.name AS candidate_name
            FROM evaluations e
            JOIN candidates c ON e.candidate_id = c.id
            {where_sql}
            ORDER BY e.id DESC
        """
        with self._get_conn() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_evaluation(row) for row in rows]

    def update_hr_review(
        self, evaluation_id: int, req: HRReviewUpdateRequest
    ) -> Optional[EvaluationResult]:
        """更新 HR 人工复核状态、复核意见及可选分档覆盖。"""
        existing = self.get_evaluation(evaluation_id)
        if not existing:
            return None
        now = _now_str()
        new_tier = req.override_tier or existing.recommendation_tier
        with self._get_conn() as conn:
            conn.execute(
                """
                UPDATE evaluations
                SET hr_review_status = ?,
                    hr_reviewer = ?,
                    hr_review_notes = ?,
                    hr_reviewed_at = ?,
                    recommendation_tier = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    req.hr_review_status,
                    req.hr_reviewer.strip(),
                    req.hr_review_notes.strip(),
                    now,
                    new_tier,
                    now,
                    evaluation_id,
                ),
            )
        return self.get_evaluation(evaluation_id)

    @staticmethod
    def _row_to_evaluation(row: sqlite3.Row) -> EvaluationResult:
        funnel_result = HardFunnelResult.model_validate_json(row["funnel_reasons"])
        verif_raw = json.loads(row["skill_verifications"])
        verifications = [SkillEvidenceItem.model_validate(item) for item in verif_raw]
        red_flag_items = json.loads(row["red_flag_items"])
        return EvaluationResult(
            evaluation_id=row["id"],
            job_id=row["job_id"],
            candidate_id=row["candidate_id"],
            candidate_name=row["candidate_name"],
            funnel_result=funnel_result,
            llm_mode=row["llm_mode"],
            skill_match_score=row["skill_match_score"],
            project_match_score=row["project_match_score"],
            total_score=row["total_score"],
            skill_verifications=verifications,
            has_red_flag=bool(row["has_red_flag"]),
            red_flag_items=red_flag_items,
            score_rationale=row["score_rationale"],
            recommendation_tier=row["recommendation_tier"],
            hr_review_status=row["hr_review_status"],
            hr_reviewer=row["hr_reviewer"],
            hr_review_notes=row["hr_review_notes"],
            hr_reviewed_at=row["hr_reviewed_at"],
            created_at=row["created_at"],
        )
