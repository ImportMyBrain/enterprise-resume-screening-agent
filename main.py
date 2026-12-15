# -*- coding: utf-8 -*-
"""
FastAPI 服务入口模块。

提供完整的「企业智能简历初筛与人岗匹配 Agent」RESTful 接口，
支持通过内置 Swagger UI（/docs）完成从岗位 JD 结构化、简历上传解析评估、
到 HR 人工复核的全流程演示。
"""

from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile

from config import DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, DEFAULT_DB_PATH, has_valid_api_key
from database import DatabaseManager
from models import (
    CandidateResponse,
    EvaluateUploadResponse,
    EvaluationResult,
    HRReviewUpdateRequest,
    JobCreateRequest,
    JobResponse,
)
from screener import MissingAPIKeyError, ResumeScreeningAgent

app = FastAPI(
    title="企业智能简历初筛与人岗匹配 Agent",
    description=(
        "MVP 核心链路：岗位 JD 结构化 → 简历多格式解析（含 PDF 双栏 bbox 坐标重排）"
        " → 两级去重（文件哈希 + 手机/邮箱）→ 纯 Python 硬性条件漏斗（0 Token）"
        " → DeepSeek Function Calling 原文证据核验与权重评分 → 分档推荐与 HR 人工复核。"
    ),
    version="1.0.0",
)

# 初始化全局数据库管理器与 Agent 实例（也可在测试中按需替换）
db = DatabaseManager(DEFAULT_DB_PATH)
agent = ResumeScreeningAgent(db=db)


@app.get("/health", tags=["系统状态"], summary="健康检查与模型配置状态")
def health_check() -> dict:
    """检查服务可用性、SQLite 数据库路径及 DeepSeek API Key 是否已配置（不暴露密钥明文）。"""
    return {
        "status": "ok",
        "service": "企业智能简历初筛与人岗匹配 Agent",
        "sqlite_db": str(db.db_path),
        "deepseek_base_url": DEEPSEEK_BASE_URL,
        "deepseek_model": DEEPSEEK_MODEL,
        "deepseek_api_key_configured": has_valid_api_key(),
    }


@app.post("/api/jobs", response_model=JobResponse, tags=["岗位管理"], summary="创建并结构化岗位 JD")
def create_job(req: JobCreateRequest) -> JobResponse:
    """
    提交原始岗位 JD 文本，自动结构化为最低学历、核心技能、最晚到岗天数与评分权重并存入数据库。
    """
    job, _ = agent.create_job(req)
    return job


@app.get("/api/jobs", response_model=List[JobResponse], tags=["岗位管理"], summary="获取岗位列表")
def list_jobs() -> List[JobResponse]:
    """查询系统中所有已创建的招聘岗位。"""
    return db.list_jobs()


@app.get("/api/jobs/{job_id}", response_model=JobResponse, tags=["岗位管理"], summary="查询单个岗位详情")
def get_job(job_id: int) -> JobResponse:
    """根据岗位 ID 获取结构化岗位要求详情。"""
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"未找到岗位 ID={job_id}")
    return job


@app.post(
    "/api/jobs/{job_id}/evaluate",
    response_model=EvaluateUploadResponse,
    tags=["简历评估"],
    summary="上传简历并执行全流程初筛与证据核验",
)
async def evaluate_resume(
    job_id: int,
    file: UploadFile = File(..., description="支持 .pdf、.docx、.md 格式简历文件"),
    offline_demo_mode: bool = Form(
        default=False,
        description="是否在未配置 DEEPSEEK_API_KEY 时启用离线规则证据核验演示模式",
    ),
) -> EvaluateUploadResponse:
    """
    上传候选人简历并执行全链路评估：
    1. 一级去重（文件 SHA-256 哈希）；
    2. 多格式解析（PDF 使用 fitz bbox 坐标重排双栏）；
    3. 候选人信息结构化与二级去重（手机号/邮箱）；
    4. 硬性条件漏斗初筛（不达标直接 0 Token 淘汰）；
    5. DeepSeek Function Calling 分维度评分与原文逐字证据核验；
    6. 自动标红不一致项并入库。
    """
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"未找到岗位 ID={job_id}")

    filename = file.filename or "resume.txt"
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")

    try:
        return agent.evaluate_resume_bytes(
            job_id=job_id,
            filename=filename,
            content=content,
            allow_offline_fallback=offline_demo_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MissingAPIKeyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get(
    "/api/candidates",
    response_model=List[CandidateResponse],
    tags=["候选人管理"],
    summary="查询已建档候选人列表",
)
def list_candidates() -> List[CandidateResponse]:
    """查看所有已通过去重校验并建档的候选人结构化档案。"""
    return db.list_candidates()


@app.get(
    "/api/evaluations",
    response_model=List[EvaluationResult],
    tags=["评估与复核"],
    summary="查询评估记录（支持按岗位/分档/复核状态/标红筛选）",
)
def list_evaluations(
    job_id: Optional[int] = Query(default=None, description="按岗位 ID 过滤"),
    recommendation_tier: Optional[str] = Query(
        default=None, description="按推荐分档过滤：强烈推荐 / 建议面试 / 人工复核 / 淘汰"
    ),
    hr_review_status: Optional[str] = Query(
        default=None, description="按 HR 复核状态过滤：无需复核 / 待复核 / 复核通过-安排面试 等"
    ),
    has_red_flag: Optional[bool] = Query(
        default=None, description="按是否触发技能与项目不一致标红过滤"
    ),
) -> List[EvaluationResult]:
    """按多种业务条件查询评估结果，便于 HR 集中处理【待复核】与【标红】简历。"""
    return db.list_evaluations(
        job_id=job_id,
        recommendation_tier=recommendation_tier,
        hr_review_status=hr_review_status,
        has_red_flag=has_red_flag,
    )


@app.get(
    "/api/evaluations/{evaluation_id}",
    response_model=EvaluationResult,
    tags=["评估与复核"],
    summary="查询单条评估详情及原文证据引用",
)
def get_evaluation(evaluation_id: int) -> EvaluationResult:
    """获取指定评估记录的完整打分依据、逐项技能原文引用与 HR 复核记录。"""
    ev = db.get_evaluation(evaluation_id)
    if not ev:
        raise HTTPException(status_code=404, detail=f"未找到评估记录 ID={evaluation_id}")
    return ev


@app.patch(
    "/api/evaluations/{evaluation_id}/review",
    response_model=EvaluationResult,
    tags=["评估与复核"],
    summary="HR 人工复核状态更新",
)
def update_hr_review(
    evaluation_id: int, req: HRReviewUpdateRequest
) -> EvaluationResult:
    """HR 对标红或待复核候选人录入人工核实意见、更新复核状态并可选覆盖最终推荐分档。"""
    updated = agent.review_evaluation(evaluation_id, req)
    if not updated:
        raise HTTPException(status_code=404, detail=f"未找到评估记录 ID={evaluation_id}")
    return updated
