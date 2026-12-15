# -*- coding: utf-8 -*-
"""
核心 Pydantic 数据模型定义模块。

严格约束岗位要求、简历解析产物、候选人结构化档案、两级去重结果、
硬性条件漏斗、DeepSeek 证据核验评分与 HR 人工复核的所有输入输出格式。
（兼容 Python 3.8+）
"""

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

# 学历等级映射表，用于硬性条件漏斗比对
EDUCATION_RANK: Dict[str, int] = {
    "不限": 0,
    "未知": 0,
    "大专": 1,
    "本科": 2,
    "硕士": 3,
    "博士": 4,
}

EducationLevel = Literal["不限", "大专", "本科", "硕士", "博士"]
CandidateEducationLevel = Literal["未知", "大专", "本科", "硕士", "博士"]
RecommendationTier = Literal["强烈推荐", "建议面试", "人工复核", "淘汰"]
HRReviewStatus = Literal[
    "无需复核",
    "待复核",
    "复核通过-安排面试",
    "复核拒绝-淘汰",
    "待进一步沟通",
]


class JobRequirement(BaseModel):
    """结构化岗位要求模型。"""

    title: str = Field(..., min_length=1, description="岗位名称")
    department: str = Field(default="研发中心", description="所属部门")
    min_education: EducationLevel = Field(default="本科", description="最低学历要求")
    required_skills: List[str] = Field(default_factory=list, description="核心必备技能列表")
    preferred_skills: List[str] = Field(default_factory=list, description="加分技能列表")
    max_arrival_days: int = Field(
        default=30,
        ge=0,
        le=365,
        description="允许最晚到岗天数（0 表示不限制）",
    )
    skill_weight: float = Field(default=0.45, ge=0.0, le=1.0, description="技能匹配度权重")
    project_weight: float = Field(default=0.55, ge=0.0, le=1.0, description="项目匹配度权重")
    summary: str = Field(default="", description="岗位核心职责摘要")

    @model_validator(mode="after")
    def validate_weights_sum(self) -> "JobRequirement":
        """校验技能权重与项目权重之和必须接近 1.0。"""
        total = round(self.skill_weight + self.project_weight, 4)
        if abs(total - 1.0) > 0.02:
            raise ValueError(
                f"技能权重({self.skill_weight})与项目权重({self.project_weight})之和必须为 1.0，当前为 {total}"
            )
        return self


class JobCreateRequest(BaseModel):
    """创建岗位接口请求体（支持自动结构化 JD，也支持显式覆盖字段）。"""

    title: Optional[str] = Field(default=None, description="岗位名称（可选，未填时从 JD 自动提取）")
    department: Optional[str] = Field(default="技术部", description="所属部门")
    raw_jd: str = Field(..., min_length=10, description="岗位原始 JD 文本")
    min_education: Optional[EducationLevel] = Field(default=None, description="可选覆盖最低学历")
    required_skills: Optional[List[str]] = Field(default=None, description="可选覆盖核心技能")
    max_arrival_days: Optional[int] = Field(default=None, ge=0, le=365, description="可选覆盖最晚到岗天数")
    skill_weight: float = Field(default=0.45, ge=0.0, le=1.0, description="技能匹配度权重")
    project_weight: float = Field(default=0.55, ge=0.0, le=1.0, description="项目匹配度权重")
    use_llm_for_jd: bool = Field(
        default=True,
        description="是否优先使用 DeepSeek 结构化 JD（无 Key 时自动回退规则解析）",
    )


class JobResponse(BaseModel):
    """岗位详情响应模型。"""

    id: int
    title: str
    department: str
    raw_jd: str
    structured_requirements: JobRequirement
    status: str
    created_at: str


class ParseResult(BaseModel):
    """简历多格式解析输出模型（包含 PDF 双栏坐标重排诊断信息）。"""

    file_type: Literal["pdf", "docx", "md"] = Field(..., description="简历文件类型")
    raw_text: str = Field(..., description="版面重排并清理后的完整文本")
    page_count: int = Field(default=1, ge=1, description="页数")
    is_two_column: bool = Field(default=False, description="是否检测到 PDF 双栏排版")
    split_x: Optional[float] = Field(default=None, description="检测到的 PDF 双栏分界 X 坐标")
    block_count: int = Field(default=0, ge=0, description="提取的文本块数量")
    debug_naive_preview: str = Field(
        default="",
        description="未重排前按 PDF 原始流顺序提取的文本片段（用于演示对比双栏防错位效果）",
    )


class CandidateProfile(BaseModel):
    """纯 Python 抽取的候选人结构化档案模型。"""

    name: str = Field(default="未知候选人", description="候选人姓名")
    phone: Optional[str] = Field(default=None, description="规范化手机号")
    email: Optional[str] = Field(default=None, description="规范化邮箱")
    education: CandidateEducationLevel = Field(default="未知", description="最高学历")
    school: str = Field(default="", description="毕业院校")
    major: str = Field(default="", description="所学专业")
    arrival_time_text: str = Field(default="", description="到岗时间原文描述")
    arrival_days: Optional[int] = Field(default=None, description="归一化到岗天数")
    claimed_skills: List[str] = Field(default_factory=list, description="技能栏宣称的技能点列表")
    skills_section_text: str = Field(default="", description="简历技能栏原文")
    projects_section_text: str = Field(default="", description="简历项目/工作经历原文")
    parse_metadata: Dict[str, Any] = Field(default_factory=dict, description="解析诊断元数据")


class CandidateResponse(BaseModel):
    """候选人主档查询响应模型。"""

    id: int
    name: str
    phone_normalized: Optional[str]
    email_normalized: Optional[str]
    education: str
    school: str
    major: str
    arrival_time_text: str
    arrival_days: Optional[int]
    source_filename: str
    file_type: str
    file_hash: str
    structured_profile: CandidateProfile
    created_at: str


class DeduplicationCheckResult(BaseModel):
    """两级去重校验结果模型。"""

    is_duplicate: bool = Field(..., description="是否命中去重规则")
    duplicate_level: Optional[Literal["file_hash", "contact_identity"]] = Field(
        default=None,
        description="命中的去重级别：file_hash（一级文件哈希）或 contact_identity（二级手机/邮箱）",
    )
    matched_field: Optional[str] = Field(default=None, description="具体命中字段")
    existing_candidate_id: Optional[int] = Field(default=None, description="已存在候选人 ID")
    existing_candidate_name: Optional[str] = Field(default=None, description="已存在候选人姓名")
    message: str = Field(..., description="中文去重提示说明")


class HardFunnelResult(BaseModel):
    """硬性条件规则漏斗初筛结果模型。"""

    passed: bool = Field(..., description="是否通过全部硬性条件")
    education_passed: bool = Field(..., description="学历是否达标")
    skills_passed: bool = Field(..., description="核心技能关键词是否达标")
    arrival_passed: bool = Field(..., description="到岗时间是否达标")
    matched_skills: List[str] = Field(default_factory=list, description="命中的核心技能")
    missing_skills: List[str] = Field(default_factory=list, description="缺失的核心技能")
    reasons: List[str] = Field(default_factory=list, description="初筛通过/淘汰原因明细")


class SkillEvidenceItem(BaseModel):
    """单项技能的原文证据核验结果模型。"""

    skill: str = Field(..., description="被核验的核心或宣称技能名称")
    claimed_in_skills_section: bool = Field(
        default=True,
        description="候选人技能栏或简历中是否宣称具备该技能",
    )
    is_verified: bool = Field(
        ...,
        description="项目/工作经历中是否存在真实可信的落地证据",
    )
    evidence_quote: str = Field(
        default="",
        description="简历项目/工作经历中的原文逐字引用（无证据则必须为空）",
    )
    quote_in_source: bool = Field(
        default=False,
        description="Python 二次校验：该引用是否真实存在于简历原文中",
    )
    analysis: str = Field(default="", description="核验说明")


class EvaluationResult(BaseModel):
    """人岗匹配完整评估结果模型。"""

    evaluation_id: int
    job_id: int
    candidate_id: int
    candidate_name: str
    funnel_result: HardFunnelResult
    llm_mode: Literal["deepseek_live", "offline_fallback", "skipped_by_funnel"]
    skill_match_score: float = Field(ge=0.0, le=100.0)
    project_match_score: float = Field(ge=0.0, le=100.0)
    total_score: float = Field(ge=0.0, le=100.0)
    skill_verifications: List[SkillEvidenceItem] = Field(default_factory=list)
    has_red_flag: bool = Field(default=False, description="是否触发技能与项目不一致标红")
    red_flag_items: List[str] = Field(default_factory=list, description="标红异常点摘要")
    score_rationale: str = Field(default="", description="评分依据与综合评语")
    recommendation_tier: RecommendationTier
    hr_review_status: HRReviewStatus
    hr_reviewer: Optional[str] = None
    hr_review_notes: Optional[str] = None
    hr_reviewed_at: Optional[str] = None
    created_at: str = ""


class EvaluateUploadResponse(BaseModel):
    """简历上传与评估接口统一响应模型。"""

    status: Literal["evaluated", "duplicate_blocked"] = Field(..., description="处理状态")
    message: str = Field(..., description="处理结果说明")
    deduplication: DeduplicationCheckResult
    parse_result: Optional[ParseResult] = None
    candidate_profile: Optional[CandidateProfile] = None
    evaluation: Optional[EvaluationResult] = None


class HRReviewUpdateRequest(BaseModel):
    """HR 人工复核状态更新请求模型。"""

    hr_review_status: Literal[
        "待复核",
        "复核通过-安排面试",
        "复核拒绝-淘汰",
        "待进一步沟通",
    ] = Field(..., description="HR 人工复核结论状态")
    hr_reviewer: str = Field(..., min_length=1, description="复核 HR 姓名")
    hr_review_notes: str = Field(default="", description="复核意见与核实记录")
    override_tier: Optional[RecommendationTier] = Field(
        default=None,
        description="可选：人工复核后覆盖最终推荐分档",
    )
