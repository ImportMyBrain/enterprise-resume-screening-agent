# -*- coding: utf-8 -*-
"""
硬性条件漏斗初筛与 DeepSeek 原文证据核验评分模块。

核心设计：
1. 第一关 · 纯 Python 硬性条件漏斗（run_hard_funnel）：
   依据岗位的最低学历、核心技能关键词、最晚到岗天数直接过滤不达标简历，
   被淘汰简历不调用大模型（0 Token 消耗）。
2. 第二关 · DeepSeek Function Calling 分维度打分与原文证据核验：
   调用 deepseek-chat（openai SDK 兼容接口）执行 tool_choice 强制结构化输出，
   要求模型逐项核验“技能栏宣称技能与项目经历是否一致”，必须输出：
   - is_verified (bool)
   - evidence_quote (简历原文逐字引用)
   同时 Python 侧会对 evidence_quote 进行原文存在性二次校验（防止大模型幻觉）。
   若存在“技能栏宣称但项目经历未体现”的不一致项，自动标红并强制流转至 HR 人工复核。
3. 第三关 · 统一编排器（ResumeScreeningAgent）：
   串联去重校验、解析、漏斗初筛、证据评分、分档入库与 HR 复核全流程。
"""

import importlib.util
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from openai import OpenAI

from config import DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, get_deepseek_api_key
from database import DatabaseManager, compute_file_hash
from models import (
    CandidateProfile,
    EDUCATION_RANK,
    EvaluateUploadResponse,
    EvaluationResult,
    HRReviewStatus,
    HRReviewUpdateRequest,
    HardFunnelResult,
    JobCreateRequest,
    JobRequirement,
    JobResponse,
    ParseResult,
    RecommendationTier,
    SkillEvidenceItem,
)

# 兼容 Python 3.8：Python 3.8 标准库自带同名内置模块 `parser`，
# 因此通过 importlib.util 按绝对路径显式加载本项目的 parser.py，避免名称遮蔽。
_LOCAL_PARSER_PATH = Path(__file__).resolve().parent / "parser.py"
_parser_spec = importlib.util.spec_from_file_location(
    "resume_local_parser", str(_LOCAL_PARSER_PATH)
)
assert _parser_spec is not None and _parser_spec.loader is not None
_local_parser = importlib.util.module_from_spec(_parser_spec)
_parser_spec.loader.exec_module(_local_parser)

extract_candidate_profile = _local_parser.extract_candidate_profile
parse_resume_bytes = _local_parser.parse_resume_bytes
structure_job_description = _local_parser.structure_job_description


class MissingAPIKeyError(RuntimeError):
    """未配置有效的 DEEPSEEK_API_KEY 时抛出的异常。"""


# 核心技能语义同义词词典：确保硬性漏斗初筛不会因大小写或中英文别名误杀候选人
_SKILL_SYNONYMS: Dict[str, List[str]] = {
    "python": ["python", "py"],
    "fastapi": ["fastapi"],
    "llm/agent": [
        "llm",
        "agent",
        "大模型",
        "大语言模型",
        "langchain",
        "langgraph",
        "function calling",
        "openai",
        "deepseek",
        "智能体",
    ],
    "llm": ["llm", "大模型", "大语言模型", "langchain", "function calling", "agent", "openai"],
    "langchain": ["langchain", "langgraph", "llm", "大模型"],
    "sql/关系型数据库": ["sql", "sqlite", "mysql", "postgresql", "关系型数据库"],
    "sql": ["sql", "sqlite", "mysql", "postgresql"],
    "sqlite": ["sqlite", "sql"],
    "mysql": ["mysql", "sql"],
    "高并发/分布式": ["高并发", "分布式", "微服务", "异步并发", "qps", "asyncio"],
    "高并发": ["高并发", "百万级 qps", "qps", "异步并发", "分布式"],
    "rag/向量检索": ["rag", "向量", "milvus", "faiss", "embedding"],
}


def _skill_keywords_for(skill: str) -> List[str]:
    """为指定技能名称展开匹配的关键词集合。"""
    key = skill.strip().lower()
    if key in _SKILL_SYNONYMS:
        return _SKILL_SYNONYMS[key]
    parts = [p.strip() for p in re.split(r"[/、,，\s]+", key) if len(p.strip()) >= 2]
    return list(dict.fromkeys([key] + parts))


def run_hard_funnel(
    job: JobRequirement, profile: CandidateProfile, raw_text: str
) -> HardFunnelResult:
    """
    纯 Python 硬性条件漏斗初筛（0 Token）。

    校验维度：
    1. 学历是否满足岗位最低学历要求；
    2. 核心必备技能关键词命中情况；
    3. 到岗时间是否满足最晚到岗天数限制。
    """
    reasons: List[str] = []

    # 1) 学历硬性门槛
    cand_rank = EDUCATION_RANK.get(profile.education, 0)
    req_rank = EDUCATION_RANK.get(job.min_education, 0)
    if req_rank == 0:
        education_passed = True
    elif cand_rank == 0:
        education_passed = False
        reasons.append(f"学历不明确（岗位要求 {job.min_education} 及以上，简历未识别出有效学历）")
    else:
        education_passed = cand_rank >= req_rank
        if not education_passed:
            reasons.append(
                f"学历不达标（候选人：{profile.education}，岗位最低要求：{job.min_education}）"
            )

    # 2) 核心技能关键词门槛（排除“求职意向：...”标题行，避免因目标岗位名称误判技能命中）
    filtered_lines = [
        ln for ln in raw_text.splitlines()
        if not re.match(r"^\s*[-*•·]?\s*求职意向[:：]", ln)
    ]
    lower_text = "\n".join(filtered_lines).lower()
    matched_skills: List[str] = []
    missing_skills: List[str] = []
    for skill in job.required_skills:
        keywords = _skill_keywords_for(skill)
        if any(kw in lower_text for kw in keywords):
            matched_skills.append(skill)
        else:
            missing_skills.append(skill)

    if not job.required_skills:
        skills_passed = True
    else:
        # 至少命中 50% 以上核心技能且至少命中 1 项，否则漏斗直接拦截
        hit_ratio = len(matched_skills) / len(job.required_skills)
        skills_passed = len(matched_skills) >= 1 and hit_ratio >= 0.5
        if not skills_passed:
            reasons.append(
                f"核心技能关键词严重缺失（命中 {len(matched_skills)}/{len(job.required_skills)} 项，"
                f"缺失：{', '.join(missing_skills)}）"
            )

    # 3) 到岗时间门槛
    if job.max_arrival_days <= 0 or profile.arrival_days is None:
        arrival_passed = True
    else:
        arrival_passed = profile.arrival_days <= job.max_arrival_days
        if not arrival_passed:
            reasons.append(
                f"到岗时间超出要求（候选人约 {profile.arrival_days} 天到岗，岗位要求 ≤ {job.max_arrival_days} 天）"
            )

    passed = education_passed and skills_passed and arrival_passed
    if passed:
        summary_msg = (
            f"通过硬性条件初筛（学历 {profile.education}，命中核心技能 "
            f"{len(matched_skills)}/{len(job.required_skills)} 项）"
        )
        if missing_skills:
            summary_msg += f"，待进一步核验技能：{', '.join(missing_skills)}"
        reasons.append(summary_msg)

    return HardFunnelResult(
        passed=passed,
        education_passed=education_passed,
        skills_passed=skills_passed,
        arrival_passed=arrival_passed,
        matched_skills=matched_skills,
        missing_skills=missing_skills,
        reasons=reasons,
    )


# ---------------------------------------------------------------------------
# DeepSeek Function Calling 权重评分与原文证据核验
# ---------------------------------------------------------------------------

EVALUATION_TOOL_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "submit_resume_evaluation",
            "description": (
                "提交候选人分维度权重打分、每项技能的项目经历原文证据核验、"
                "以及技能栏与项目经历一致性检查结果。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_match_score": {
                        "type": "number",
                        "description": "核心技能与岗位技术栈的匹配度得分（0~100）",
                    },
                    "project_match_score": {
                        "type": "number",
                        "description": "项目经历深度、真实落地证据与岗位的匹配度得分（0~100）",
                    },
                    "score_rationale": {
                        "type": "string",
                        "description": "详细中文评分依据，说明优势、短板及证据是否充分",
                    },
                    "skill_verifications": {
                        "type": "array",
                        "description": (
                            "逐项技能的原文证据核验列表。必须覆盖岗位全部核心技能，"
                            "以及候选人技能栏中宣称的重点/高阶能力（如高并发、分布式等）。"
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "skill": {"type": "string", "description": "技能名称"},
                                "claimed_in_skills_section": {
                                    "type": "boolean",
                                    "description": "候选人是否在技能栏/简历中宣称掌握该技能",
                                },
                                "is_verified": {
                                    "type": "boolean",
                                    "description": "项目/工作经历中是否有具体的实践或数据佐证。仅在技能栏写过一律为 false",
                                },
                                "evidence_quote": {
                                    "type": "string",
                                    "description": (
                                        "从简历【项目经历/工作经历】原文中逐字摘录的佐证原句；"
                                        "若 is_verified 为 false，必须返回空字符串"
                                    ),
                                },
                                "analysis": {
                                    "type": "string",
                                    "description": "中文核验说明（为什么通过或为什么疑似虚标/缺少佐证）",
                                },
                            },
                            "required": [
                                "skill",
                                "claimed_in_skills_section",
                                "is_verified",
                                "evidence_quote",
                                "analysis",
                            ],
                        },
                    },
                    "inconsistency_detected": {
                        "type": "boolean",
                        "description": "是否存在技能栏夸大/宣称但项目经历完全未体现的不一致情况",
                    },
                    "inconsistency_summary": {
                        "type": "string",
                        "description": "不一致情况摘要（无则为空字符串）",
                    },
                },
                "required": [
                    "skill_match_score",
                    "project_match_score",
                    "score_rationale",
                    "skill_verifications",
                    "inconsistency_detected",
                    "inconsistency_summary",
                ],
            },
        },
    }
]


def verify_quote_in_source(quote: str, source_text: str) -> bool:
    """
    Python 侧原文引用存在性校验：
    去除多余空白与常见中英文标点差异后，验证大模型返回的 evidence_quote 是否真实出自简历原文，
    防止模型捏造证据。
    """
    if not quote or not source_text:
        return False

    def _compact(s: str) -> str:
        return re.sub(r"[\s，。、；：\"'“”‘’（）()\-—·]+", "", s).lower()

    compact_quote = _compact(quote)
    compact_source = _compact(source_text)
    if len(compact_quote) < 4:
        return False
    return compact_quote in compact_source


def _determine_tier_and_status(
    total_score: float, has_red_flag: bool
) -> Tuple[RecommendationTier, HRReviewStatus]:
    """根据综合得分与标红状态确定推荐分档及 HR 复核状态。"""
    if has_red_flag:
        return "人工复核", "待复核"
    if total_score >= 80.0:
        return "强烈推荐", "无需复核"
    if total_score >= 65.0:
        return "建议面试", "无需复核"
    if total_score >= 50.0:
        return "人工复核", "待复核"
    return "淘汰", "无需复核"


def _evaluate_with_deepseek(
    job: JobRequirement, profile: CandidateProfile, raw_text: str, api_key: str
) -> dict:
    """调用 DeepSeek Function Calling 接口完成权重评分与原文证据核验。"""
    client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL, timeout=60.0)

    system_prompt = (
        "你是企业级技术招聘专家与反简历注水核验官。\n"
        "请严格对照【岗位结构化要求】与【候选人简历全文】，调用工具 submit_resume_evaluation 输出客观评分与核验结果。\n"
        "铁律如下：\n"
        "1. 必须核验岗位要求的全部核心技能，同时重点审查候选人【技能栏】中宣称的高阶技能（如高并发、分布式、百万QPS、大模型微调等）。\n"
        "2. is_verified 为 true 的唯一条件：在候选人的【项目经历/工作经历】中存在明确、具体的技术实现、架构动作或量化结果。\n"
        "3. 如果某项技能只出现在【专业技能】栏中，而【项目经历/工作经历】完全未体现或只有单机/小规模 CRUD，必须把 is_verified 设为 false，"
        "evidence_quote 设为 \"\"（空字符串），并将 inconsistency_detected 设为 true。\n"
        "4. evidence_quote 必须是从简历原文逐字复制的句子片段，严禁改写、概括或编造。"
    )

    user_prompt = (
        f"【岗位要求】\n"
        f"- 岗位名称：{job.title}\n"
        f"- 最低学历：{job.min_education}\n"
        f"- 核心技能：{', '.join(job.required_skills)}\n"
        f"- 加分技能：{', '.join(job.preferred_skills) or '无'}\n"
        f"- 评分权重：技能占比 {job.skill_weight:.0%}，项目经验占比 {job.project_weight:.0%}\n"
        f"- 职责摘要：{job.summary}\n\n"
        f"【候选人结构化信息】\n"
        f"- 姓名：{profile.name}｜学历：{profile.education}｜学校：{profile.school}｜到岗：{profile.arrival_time_text or '未说明'}\n"
        f"- 技能栏宣称点：{', '.join(profile.claimed_skills) or '未单独分节'}\n\n"
        f"【候选人简历原文（已经双栏坐标重排）】\n"
        f"{raw_text}"
    )

    resp = client.chat.completions.create(
        model=DEEPSEEK_MODEL,
        temperature=0.1,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        tools=EVALUATION_TOOL_SCHEMA,
        tool_choice={
            "type": "function",
            "function": {"name": "submit_resume_evaluation"},
        },
    )
    tool_calls = resp.choices[0].message.tool_calls or []
    if not tool_calls:
        raise RuntimeError("DeepSeek 未返回预期的 Function Calling 工具调用结果。")
    return json.loads(tool_calls[0].function.arguments)


def _find_evidence_sentence(keywords: List[str], project_text: str) -> str:
    """离线兜底核验器辅助：从项目经历原文中检索真实包含目标技能关键词的整句。"""
    sentences = [
        s.strip()
        for s in re.split(r"[\n。；;]+", project_text)
        if len(s.strip()) >= 6
    ]
    for sent in sentences:
        lower_sent = sent.lower()
        if any(kw in lower_sent for kw in keywords):
            return sent
    return ""


def _evaluate_offline_fallback(
    job: JobRequirement, profile: CandidateProfile, raw_text: str
) -> dict:
    """
    离线规则化证据核验兜底引擎（仅在未配置 DEEPSEEK_API_KEY 且显式允许离线演示时启用）。
    绝不伪造 DeepSeek 返回，调用方会在最终结果中明确标示 llm_mode='offline_fallback'。
    """
    projects_text = profile.projects_section_text or raw_text
    skills_text = profile.skills_section_text or ""

    # 需要核验的目标清单：岗位核心技能 + 技能栏中出现的高阶/易夸大词汇
    targets: List[str] = list(job.required_skills)
    high_risk_claims = [
        ("高并发/分布式", ["高并发", "分布式", "百万级qps", "百万级 qps", "微服务"]),
    ]
    for label, pats in high_risk_claims:
        if any(p in skills_text.lower() for p in pats) and label not in targets:
            targets.append(label)

    verifications = []
    verified_count = 0
    red_flags: List[str] = []

    for skill in targets:
        kws = _skill_keywords_for(skill)
        claimed = any(kw in skills_text.lower() or kw in raw_text.lower() for kw in kws)
        quote = _find_evidence_sentence(kws, projects_text)

        # 特殊反注水检查：若技能为高并发/分布式，但找到的句子包含明显“单线程/仅50人”等反证，也判为未证实
        if quote and skill == "高并发/分布式":
            if any(neg in quote for neg in ("单线程", "50 人", "50人", "本地单机", "无高并发")):
                quote = ""

        is_verified = bool(quote)
        if is_verified:
            verified_count += 1
            analysis = "项目经历中检索到明确实现细节与原文引用，技能属实。"
        else:
            analysis = (
                "技能栏或简历中宣称了该能力，但项目/工作经历原文中未发现具体落地或量化佐证。"
                if claimed
                else "简历及项目经历中均未体现该项核心技能。"
            )
            if claimed:
                red_flags.append(f"技能「{skill}」仅在技能栏宣称，项目经历中未见佐证")

        verifications.append(
            {
                "skill": skill,
                "claimed_in_skills_section": claimed,
                "is_verified": is_verified,
                "evidence_quote": quote,
                "analysis": analysis,
            }
        )

    total_targets = max(len(targets), 1)
    claimed_ratio = sum(1 for v in verifications if v["claimed_in_skills_section"]) / total_targets
    verified_ratio = verified_count / total_targets

    skill_score = round(min(100.0, 55.0 + claimed_ratio * 37.0), 2)
    project_score = round(min(100.0, 35.0 + verified_ratio * 58.0), 2)
    if red_flags:
        project_score = min(project_score, 62.0)

    rationale = (
        f"【离线规则证据核验兜底模式】共核验 {total_targets} 项核心及高阶宣称技能，"
        f"其中 {verified_count} 项在项目经历中找到逐字原文佐证。"
    )
    if red_flags:
        rationale += " 注意：检测到技能与项目不一致项（" + "；".join(red_flags) + "），已自动标红并流转 HR 人工复核。"
    else:
        rationale += " 技能声明与项目实践高度一致，技术落地证据充分。"

    return {
        "skill_match_score": skill_score,
        "project_match_score": project_score,
        "score_rationale": rationale,
        "skill_verifications": verifications,
        "inconsistency_detected": bool(red_flags),
        "inconsistency_summary": "；".join(red_flags),
    }


def score_and_verify(
    job: JobRequirement,
    profile: CandidateProfile,
    raw_text: str,
    allow_offline_fallback: bool = False,
) -> Tuple[
    str,
    float,
    float,
    float,
    List[SkillEvidenceItem],
    bool,
    List[str],
    str,
    RecommendationTier,
    HRReviewStatus,
]:
    """
    执行大模型分维度权重打分、原文证据核验及标红流转判定。
    """
    api_key = get_deepseek_api_key()
    llm_mode = "deepseek_live"
    payload: Optional[dict] = None

    if api_key:
        try:
            payload = _evaluate_with_deepseek(job, profile, raw_text, api_key)
        except Exception as exc:
            if not allow_offline_fallback:
                raise RuntimeError(f"DeepSeek 接口调用失败：{exc}") from exc
            llm_mode = "offline_fallback"
            payload = _evaluate_offline_fallback(job, profile, raw_text)
    else:
        if not allow_offline_fallback:
            raise MissingAPIKeyError(
                "未检测到有效的 DEEPSEEK_API_KEY。请在项目 `.env` 文件或系统环境变量中配置后重试，"
                "或在 Swagger 接口传参中开启 `offline_demo_mode=true` 进行离线规则演示。"
            )
        llm_mode = "offline_fallback"
        payload = _evaluate_offline_fallback(job, profile, raw_text)

    skill_score = max(0.0, min(100.0, float(payload.get("skill_match_score", 0.0))))
    project_score = max(0.0, min(100.0, float(payload.get("project_match_score", 0.0))))
    # 使用 Python 严格按岗位配置权重计算加权总分，防止模型算术误差
    total_score = round(
        skill_score * job.skill_weight + project_score * job.project_weight, 2
    )

    verification_source = profile.projects_section_text or raw_text
    raw_verifs = payload.get("skill_verifications", [])
    skill_verifications: List[SkillEvidenceItem] = []
    red_flag_items: List[str] = []

    for item in raw_verifs:
        skill_name = str(item.get("skill", "")).strip()
        claimed = bool(item.get("claimed_in_skills_section", True))
        is_verified = bool(item.get("is_verified", False))
        quote = str(item.get("evidence_quote", "") or "").strip()
        analysis = str(item.get("analysis", "") or "").strip()

        quote_in_source = verify_quote_in_source(quote, verification_source) or verify_quote_in_source(
            quote, raw_text
        )
        # 若模型声称已核验但未给出可定位到简历原文的引用，则降级为待核实状态并触发人工复核提示
        if is_verified and not quote_in_source:
            is_verified = False
            analysis = (analysis + " [系统二次校验提示：模型给出的引用未在简历项目原文中精确匹配]").strip()

        if claimed and not is_verified:
            red_flag_items.append(f"技能「{skill_name}」在技能栏宣称，但项目经历未提供充分原文佐证")

        skill_verifications.append(
            SkillEvidenceItem(
                skill=skill_name,
                claimed_in_skills_section=claimed,
                is_verified=is_verified,
                evidence_quote=quote if is_verified else "",
                quote_in_source=quote_in_source,
                analysis=analysis,
            )
        )

    inconsistency_summary = str(payload.get("inconsistency_summary", "") or "").strip()
    if bool(payload.get("inconsistency_detected", False)) and inconsistency_summary:
        if inconsistency_summary not in red_flag_items:
            red_flag_items.insert(0, inconsistency_summary)

    has_red_flag = bool(red_flag_items) or bool(payload.get("inconsistency_detected", False))
    rationale = str(payload.get("score_rationale", "") or "").strip()
    tier, hr_status = _determine_tier_and_status(total_score, has_red_flag)

    return (
        llm_mode,
        round(skill_score, 2),
        round(project_score, 2),
        total_score,
        skill_verifications,
        has_red_flag,
        red_flag_items,
        rationale,
        tier,
        hr_status,
    )


# ---------------------------------------------------------------------------
# 统一业务编排器（供 FastAPI 与 demo.py 共用）
# ---------------------------------------------------------------------------

class ResumeScreeningAgent:
    """企业智能简历初筛与人岗匹配 Agent 核心编排类。"""

    def __init__(self, db: Optional[DatabaseManager] = None) -> None:
        self.db = db or DatabaseManager()

    def create_job(self, req: JobCreateRequest) -> Tuple[JobResponse, str]:
        """结构化岗位 JD 并入库。"""
        structured, parser_source = structure_job_description(req)
        job = self.db.create_job(raw_jd=req.raw_jd, req=structured)
        return job, parser_source

    def evaluate_resume_bytes(
        self,
        job_id: int,
        filename: str,
        content: bytes,
        allow_offline_fallback: bool = False,
    ) -> EvaluateUploadResponse:
        """
        执行完整人岗匹配评估流水线：
        一级哈希去重 → 多格式解析（含 PDF 双栏 bbox 重排） → 候选人信息结构化
        → 二级手机/邮箱去重 → 候选人入库 → 硬性条件漏斗初筛 → DeepSeek 证据核验评分
        → 分档与 HR 人工复核流转入库。
        """
        job = self.db.get_job(job_id)
        if not job:
            raise ValueError(f"岗位 ID={job_id} 不存在")

        # 1) 一级去重：计算文件 SHA-256 哈希
        file_hash = compute_file_hash(content)
        level1_check = self.db.check_level1_file_hash(file_hash)
        if level1_check.is_duplicate:
            return EvaluateUploadResponse(
                status="duplicate_blocked",
                message=level1_check.message,
                deduplication=level1_check,
            )

        # 2) 解析简历文本（PDF 自动执行 bbox 双栏重排）
        parse_result: ParseResult = parse_resume_bytes(filename, content)

        # 3) 纯 Python 提取候选人结构化档案（0 Token）
        profile: CandidateProfile = extract_candidate_profile(parse_result)

        # 4) 二级去重：手机号 / 邮箱唯一性校验
        level2_check = self.db.check_level2_contact_identity(
            phone=profile.phone, email=profile.email
        )
        if level2_check.is_duplicate:
            return EvaluateUploadResponse(
                status="duplicate_blocked",
                message=level2_check.message,
                deduplication=level2_check,
                parse_result=parse_result,
                candidate_profile=profile,
            )

        # 5) 候选人主档入库
        candidate = self.db.create_candidate(
            profile=profile,
            source_filename=filename,
            file_type=parse_result.file_type,
            file_hash=file_hash,
            raw_text=parse_result.raw_text,
        )

        # 6) 纯 Python 硬性条件漏斗初筛
        funnel_result = run_hard_funnel(
            job=job.structured_requirements,
            profile=profile,
            raw_text=parse_result.raw_text,
        )

        if not funnel_result.passed:
            # 漏斗淘汰：不调用大模型，直接写入淘汰记录（0 Token）
            evaluation = self.db.create_evaluation(
                job_id=job_id,
                candidate_id=candidate.id,
                funnel_result=funnel_result,
                llm_mode="skipped_by_funnel",
                skill_match_score=0.0,
                project_match_score=0.0,
                total_score=0.0,
                skill_verifications=[],
                has_red_flag=False,
                red_flag_items=[],
                score_rationale="硬性条件规则漏斗未通过，已自动淘汰（节省大模型 Token）："
                + "；".join(funnel_result.reasons),
                recommendation_tier="淘汰",
                hr_review_status="无需复核",
            )
            return EvaluateUploadResponse(
                status="evaluated",
                message=f"候选人「{candidate.name}」在硬性条件漏斗初筛阶段被淘汰。",
                deduplication=level2_check,
                parse_result=parse_result,
                candidate_profile=profile,
                evaluation=evaluation,
            )

        # 7) 通过漏斗：调用 DeepSeek Function Calling 进行分维度打分与原文证据核验
        (
            llm_mode,
            skill_score,
            project_score,
            total_score,
            verifications,
            has_red_flag,
            red_flag_items,
            rationale,
            tier,
            hr_status,
        ) = score_and_verify(
            job=job.structured_requirements,
            profile=profile,
            raw_text=parse_result.raw_text,
            allow_offline_fallback=allow_offline_fallback,
        )

        # 8) 评估结果落库
        evaluation = self.db.create_evaluation(
            job_id=job_id,
            candidate_id=candidate.id,
            funnel_result=funnel_result,
            llm_mode=llm_mode,
            skill_match_score=skill_score,
            project_match_score=project_score,
            total_score=total_score,
            skill_verifications=verifications,
            has_red_flag=has_red_flag,
            red_flag_items=red_flag_items,
            score_rationale=rationale,
            recommendation_tier=tier,
            hr_review_status=hr_status,
        )

        return EvaluateUploadResponse(
            status="evaluated",
            message=(
                f"候选人「{candidate.name}」评估完成，推荐分档：{tier}，"
                f"HR 复核状态：{hr_status}。"
            ),
            deduplication=level2_check,
            parse_result=parse_result,
            candidate_profile=profile,
            evaluation=evaluation,
        )

    def review_evaluation(
        self, evaluation_id: int, req: HRReviewUpdateRequest
    ) -> Optional[EvaluationResult]:
        """HR 人工复核状态更新。"""
        return self.db.update_hr_review(evaluation_id, req)
