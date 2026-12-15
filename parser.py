# -*- coding: utf-8 -*-
"""
简历多格式解析与岗位/候选人信息结构化模块。

核心能力：
1. 支持 PDF、Word（.docx）、Markdown（.md）三种简历格式解析。
2. PDF 解析使用 PyMuPDF (fitz) 读取每个文本块的 bbox=(x0, y0, x1, y1) 坐标：
   - 自动扫描页面垂直空隙（gutter），识别双栏排版并计算最佳分栏线 split_x；
   - 按“通栏条带（Band）→ 完整左栏（由上到下）→ 完整右栏（由上到下）”重排文本块，
     彻底解决传统顺序提取导致双栏简历左右文字串行/错位的问题。
3. 岗位 JD 结构化：优先调用 DeepSeek Function Calling；未配置 Key 或离线演示时回退纯 Python 规则解析。
4. 候选人信息结构化：全程纯 Python（0 Token），抽取姓名、手机、邮箱、学历、院校、专业、
   到岗时间（含归一化天数）、技能栏列表与项目经历原文分段。
"""

import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from docx import Document
from openai import OpenAI

from config import DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, get_deepseek_api_key
from database import normalize_email, normalize_phone
from models import (
    CandidateEducationLevel,
    CandidateProfile,
    EducationLevel,
    JobCreateRequest,
    JobRequirement,
    ParseResult,
)

# ---------------------------------------------------------------------------
# 1. PDF bbox 双栏检测与重排算法
# ---------------------------------------------------------------------------

def _detect_split_x(
    blocks: List[Tuple[float, float, float, float, str]], page_width: float
) -> Optional[float]:
    """
    基于文本块/行 bbox=(x0, y0, x1, y1) 自动检测页面是否存在双栏排版，并返回最优分栏 X 坐标。

    判定逻辑：
    1. 在页面水平中部 [22%, 78%] 区间以 2pt 步长扫描候选垂直分割线 x；
    2. 对每个候选 x，区分“跨越分割线的通栏行”与“分居左右两侧的栏内行”；
    3. 允许少量通栏行（如顶部姓名/求职意向/说明栏，占比 ≤ 20% 且不超过 5 行），
       要求左右两侧各有至少 3 行、两侧水平安全空隙（gutter）≥ 8pt、且垂直 Y 轴存在实质并排重叠；
    4. 选择跨越行最少且 gutter 最大的区间中点作为 split_x。
    """
    if len(blocks) < 6 or page_width <= 0:
        return None

    scan_start = page_width * 0.22
    scan_end = page_width * 0.78
    step = 2.0
    max_allowed_crossing = min(5, max(2, int(len(blocks) * 0.20)))

    best_candidates: List[Tuple[int, float, float]] = []  # (crossing_count, gutter, x)
    x = scan_start
    while x <= scan_end:
        crossing_blocks = [b for b in blocks if b[0] < x - 4.0 and b[2] > x + 4.0]
        if len(crossing_blocks) <= max_allowed_crossing:
            non_cross = [b for b in blocks if not (b[0] < x - 4.0 and b[2] > x + 4.0)]
            left_blocks = [b for b in non_cross if (b[0] + b[2]) / 2.0 < x]
            right_blocks = [b for b in non_cross if (b[0] + b[2]) / 2.0 >= x]
            if len(left_blocks) >= 3 and len(right_blocks) >= 3:
                max_left_x1 = max(b[2] for b in left_blocks)
                min_right_x0 = min(b[0] for b in right_blocks)
                gutter = min_right_x0 - max_left_x1
                if gutter >= 8.0:
                    # 验证左右栏在 Y 轴方向确实并排共存
                    left_min_y = min(b[1] for b in left_blocks)
                    left_max_y = max(b[3] for b in left_blocks)
                    right_min_y = min(b[1] for b in right_blocks)
                    right_max_y = max(b[3] for b in right_blocks)
                    y_overlap = min(left_max_y, right_max_y) - max(left_min_y, right_min_y)
                    if y_overlap >= 20.0:
                        best_candidates.append((len(crossing_blocks), gutter, x))
        x += step

    if not best_candidates:
        return None

    min_cross = min(c[0] for c in best_candidates)
    best_group = [c for c in best_candidates if c[0] == min_cross]
    max_gutter = max(c[1] for c in best_group)
    top_xs = [c[2] for c in best_group if abs(c[1] - max_gutter) <= 2.0]
    split_x = sum(top_xs) / len(top_xs)
    return round(split_x, 2)


def _reorder_page_blocks(
    blocks: List[Tuple[float, float, float, float, str]],
    page_width: float,
) -> Tuple[List[str], bool, Optional[float]]:
    """
    对单页 PDF 文本块执行坐标重排。

    返回：(重排后的文本块列表, 是否检测到双栏, split_x)。
    """
    split_x = _detect_split_x(blocks, page_width)
    if split_x is None:
        # 单栏页面：按纵向 y0（4pt 容差行对齐）再横向 x0 排序
        ordered = sorted(blocks, key=lambda b: (round(b[1] / 4.0), b[0]))
        return [b[4] for b in ordered], False, None

    # 双栏页面：划分通栏块（spanning）、左栏块（left）、右栏块（right）
    spanning: List[Tuple[float, float, float, float, str]] = []
    left_col: List[Tuple[float, float, float, float, str]] = []
    right_col: List[Tuple[float, float, float, float, str]] = []

    for b in blocks:
        x0, _, x1, _, _ = b
        if x0 < split_x - 8.0 and x1 > split_x + 8.0:
            spanning.append(b)
        elif (x0 + x1) / 2.0 < split_x:
            left_col.append(b)
        else:
            right_col.append(b)

    spanning.sort(key=lambda b: (b[1], b[0]))

    # 使用通栏块的 Y 坐标把页面切分成若干垂直条带（Band），避免顶部通栏信息与正文混合
    bands: List[Tuple[float, float, Optional[Tuple[float, float, float, float, str]]]] = []
    prev_y = float("-inf")
    for sb in spanning:
        bands.append((prev_y, sb[1], sb))
        prev_y = sb[3]
    bands.append((prev_y, float("inf"), None))

    ordered_texts: List[str] = []
    used_left = set()
    used_right = set()

    for band_start, band_end, span_block in bands:
        band_left = [
            (idx, b)
            for idx, b in enumerate(left_col)
            if idx not in used_left and (b[1] + b[3]) / 2.0 >= band_start and (b[1] + b[3]) / 2.0 < band_end
        ]
        band_right = [
            (idx, b)
            for idx, b in enumerate(right_col)
            if idx not in used_right and (b[1] + b[3]) / 2.0 >= band_start and (b[1] + b[3]) / 2.0 < band_end
        ]

        band_left.sort(key=lambda item: (item[1][1], item[1][0]))
        band_right.sort(key=lambda item: (item[1][1], item[1][0]))

        for idx, b in band_left:
            used_left.add(idx)
            ordered_texts.append(b[4])
        for idx, b in band_right:
            used_right.add(idx)
            ordered_texts.append(b[4])

        if span_block is not None:
            ordered_texts.append(span_block[4])

    return ordered_texts, True, split_x


def parse_pdf_with_layout(content: bytes) -> ParseResult:
    """
    使用 PyMuPDF (fitz) 按行级 bbox 坐标解析 PDF 简历，自动重排双栏文字顺序。

    设计说明：
    PyMuPDF 默认的 `get_text("blocks")` 在左右两栏垂直有重叠时，容易把左栏与右栏错误合并成同一个大块；
    因此这里直接读取 `get_text("dict")` 中的逐行 `bbox=(x0, y0, x1, y1)` 坐标，
    再结合 `_detect_split_x` 与 `_reorder_page_blocks` 执行精准的“通栏 → 完整左栏 → 完整右栏”重排。
    """
    doc = fitz.open(stream=content, filetype="pdf")
    all_page_texts: List[str] = []
    naive_snippets: List[str] = []
    detected_two_col = False
    detected_split_x: Optional[float] = None
    total_blocks = 0

    try:
        page_count = len(doc)
        for page in doc:
            # 保留未做坐标重排的传统 blocks/y 排序提取结果，仅用于演示对照
            if not naive_snippets:
                raw_blocks = [
                    b for b in page.get_text("blocks")
                    if len(b) >= 7 and b[6] == 0 and (b[4] or "").strip()
                ]
                if raw_blocks:
                    naive_snippets.append("\n".join((b[4] or "").strip() for b in raw_blocks))

            page_dict = page.get_text("dict")
            line_items: List[Tuple[float, float, float, float, str]] = []
            for blk in page_dict.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines", []):
                    spans = line.get("spans", [])
                    line_text = "".join(s.get("text", "") for s in spans).strip()
                    if not line_text:
                        continue
                    bbox = line.get("bbox", (0.0, 0.0, 0.0, 0.0))
                    line_items.append(
                        (
                            float(bbox[0]),
                            float(bbox[1]),
                            float(bbox[2]),
                            float(bbox[3]),
                            line_text,
                        )
                    )

            total_blocks += len(line_items)
            ordered_texts, is_two_col, split_x = _reorder_page_blocks(
                line_items, float(page.rect.width)
            )
            if is_two_col:
                detected_two_col = True
                detected_split_x = split_x

            all_page_texts.append("\n".join(ordered_texts))
    finally:
        doc.close()

    full_text = _normalize_parsed_text("\n\n".join(all_page_texts))
    return ParseResult(
        file_type="pdf",
        raw_text=full_text,
        page_count=max(page_count, 1),
        is_two_column=detected_two_col,
        split_x=detected_split_x,
        block_count=total_blocks,
        debug_naive_preview="\n".join(naive_snippets)[:700],
    )


# ---------------------------------------------------------------------------
# 2. Word (.docx) 与 Markdown (.md) 解析
# ---------------------------------------------------------------------------

def parse_docx_bytes(content: bytes) -> ParseResult:
    """使用 python-docx 按文档自然顺序解析段落与表格内容。"""
    doc = Document(io.BytesIO(content))
    lines: List[str] = []

    # 按 body 子元素顺序遍历，防止把表格全部排到段落之后
    para_map = {p._element: p for p in doc.paragraphs}
    table_map = {t._element: t for t in doc.tables}

    for child in doc.element.body:
        if child in para_map:
            text = para_map[child].text.strip()
            if text:
                lines.append(text)
        elif child in table_map:
            table = table_map[child]
            for row in table.rows:
                row_cells: List[str] = []
                seen_cells = set()
                for cell in row.cells:
                    # 处理 Word 合并单元格重复引用
                    if id(cell._tc) in seen_cells:
                        continue
                    seen_cells.add(id(cell._tc))
                    cell_txt = " ".join(
                        p.text.strip() for p in cell.paragraphs if p.text.strip()
                    )
                    if cell_txt:
                        row_cells.append(cell_txt)
                if row_cells:
                    lines.append(" | ".join(row_cells))

    full_text = _normalize_parsed_text("\n".join(lines))
    return ParseResult(
        file_type="docx",
        raw_text=full_text,
        page_count=1,
        is_two_column=False,
        block_count=len(lines),
    )


def parse_markdown_bytes(content: bytes) -> ParseResult:
    """解析 Markdown 格式简历，保留完整句子以便原文引用精准匹配。"""
    text: Optional[str] = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = content.decode("utf-8", errors="replace")

    cleaned_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 去除 Markdown 标题前缀与加粗星号，保留列表符号与文本正文
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        cleaned_lines.append(line.strip())

    full_text = _normalize_parsed_text("\n".join(cleaned_lines))
    return ParseResult(
        file_type="md",
        raw_text=full_text,
        page_count=1,
        is_two_column=False,
        block_count=len(cleaned_lines),
    )


def _normalize_parsed_text(text: str) -> str:
    """统一清理多余空行与全角不间断空格，保持每行可读性。"""
    text = text.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def parse_resume_bytes(filename: str, content: bytes) -> ParseResult:
    """
    简历解析统一入口：根据文件扩展名分发至 PDF / DOCX / MD 解析器。
    """
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return parse_pdf_with_layout(content)
    if ext == ".docx":
        return parse_docx_bytes(content)
    if ext in (".md", ".markdown", ".txt"):
        return parse_markdown_bytes(content)
    raise ValueError(f"暂不支持的文件格式：{ext}。当前仅支持 .pdf、.docx、.md")


# ---------------------------------------------------------------------------
# 3. 岗位 JD 结构化（支持 DeepSeek Function Calling 与纯 Python 规则兜底）
# ---------------------------------------------------------------------------

_JD_TOOL_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "extract_job_requirements",
            "description": "从招聘岗位原始 JD 中抽取结构化的硬性条件与核心技能要求",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "岗位名称"},
                    "department": {"type": "string", "description": "所属部门"},
                    "min_education": {
                        "type": "string",
                        "enum": ["不限", "大专", "本科", "硕士", "博士"],
                        "description": "最低学历要求",
                    },
                    "required_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "核心必备技能关键词列表（建议 3~8 项）",
                    },
                    "preferred_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "加分技能列表",
                    },
                    "max_arrival_days": {
                        "type": "integer",
                        "description": "最晚允许到岗天数（如1个月=30，两周=14，不限=0）",
                    },
                    "summary": {"type": "string", "description": "一句话岗位职责摘要"},
                },
                "required": [
                    "title",
                    "min_education",
                    "required_skills",
                    "max_arrival_days",
                    "summary",
                ],
            },
        },
    }
]

# 常见技术技能词库，用于纯 Python 规则抽取 JD 技能与候选人技能
_KNOWN_SKILL_PATTERNS: List[Tuple[str, str]] = [
    (r"python", "Python"),
    (r"fastapi", "FastAPI"),
    (r"django", "Django"),
    (r"flask", "Flask"),
    (r"langchain|langgraph", "LangChain"),
    (r"大模型|llm|大语言模型|function\s*calling|agent|智能体", "LLM/Agent"),
    (r"sqlite|mysql|postgresql|sql", "SQL/关系型数据库"),
    (r"redis", "Redis"),
    (r"docker", "Docker"),
    (r"kubernetes|k8s", "Kubernetes"),
    (r"pytorch|tensorflow", "深度学习框架"),
    (r"rag|向量数据库|milvus|faiss", "RAG/向量检索"),
    (r"高并发|分布式|微服务|百万级\s*qps|异步并发", "高并发/分布式"),
    (r"java", "Java"),
    (r"go|golang", "Go"),
    (r"react|vue|typescript", "前端开发"),
]


def _extract_arrival_days_from_text(text: str) -> Tuple[str, Optional[int]]:
    """从文本中提取到岗时间表达并归一化为天数。"""
    if re.search(r"随时到岗|立即到岗|马上到岗|一周内到岗|立即可到", text):
        if "一周" in text:
            return "一周内到岗", 7
        return "随时/立即到岗", 0

    patterns = [
        (r"(\d+)\s*天(?:内|以内)?(?:到岗|入职)", 1),
        (r"(\d+)\s*周(?:内|以内)?(?:到岗|入职)", 7),
        (r"(\d+)\s*个?月(?:内|以内)?(?:到岗|入职)", 30),
        (r"(?:一|1)\s*周(?:内|以内)?", 7),
        (r"(?:两|二|2)\s*周(?:内|以内)?", 14),
        (r"(?:一|1)\s*个?月(?:内|以内)?", 30),
        (r"(?:两|二|2)\s*个?月(?:内|以内)?", 60),
    ]
    for pat, unit in patterns:
        m = re.search(pat, text)
        if m:
            matched_str = m.group(0)
            if m.groups():
                days = int(m.group(1)) * unit
            else:
                days = unit
            return matched_str, days
    return "", None


def _structure_jd_by_rules(raw_jd: str, req: JobCreateRequest) -> JobRequirement:
    """纯 Python 规则解析岗位 JD（用于离线模式或无 API Key 兜底）。"""
    first_line = next((ln.strip() for ln in raw_jd.splitlines() if ln.strip()), "AI Agent 开发工程师")
    title = req.title or re.sub(r"^(?:招聘岗位|岗位名称|职位)[:：]\s*", "", first_line)[:40]

    min_edu: EducationLevel = "不限"
    for edu in ("博士", "硕士", "本科", "大专"):
        if edu in raw_jd:
            min_edu = edu  # 取文档中提到的明确学历门槛
            break
    # 若出现“本科及以上”，优先保证不会误判
    if "本科及以上" in raw_jd:
        min_edu = "本科"
    elif "硕士及以上" in raw_jd:
        min_edu = "硕士"

    found_skills: List[str] = []
    lower_jd = raw_jd.lower()
    for pat, label in _KNOWN_SKILL_PATTERNS:
        if re.search(pat, lower_jd, re.IGNORECASE) and label not in found_skills:
            found_skills.append(label)

    _, arrival_days = _extract_arrival_days_from_text(raw_jd)
    if arrival_days is None:
        arrival_days = 30

    return JobRequirement(
        title=title,
        department=req.department or "技术部",
        min_education=req.min_education or min_edu,
        required_skills=req.required_skills if req.required_skills is not None else found_skills[:6],
        preferred_skills=found_skills[6:],
        max_arrival_days=req.max_arrival_days if req.max_arrival_days is not None else arrival_days,
        skill_weight=req.skill_weight,
        project_weight=req.project_weight,
        summary=raw_jd.strip().replace("\n", " ")[:120],
    )


def structure_job_description(req: JobCreateRequest) -> Tuple[JobRequirement, str]:
    """
    将原始岗位 JD 结构化为 JobRequirement。

    返回：(JobRequirement, 解析来源标记 "deepseek_live" | "rule_fallback")
    """
    api_key = get_deepseek_api_key()
    if req.use_llm_for_jd and api_key:
        try:
            client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL, timeout=30.0)
            resp = client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                temperature=0.0,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是资深企业招聘架构师。请严格提取岗位 JD 中的最低学历、核心必备技能、"
                            "加分技能与最晚到岗天数，并调用 extract_job_requirements 返回结构化结果。"
                        ),
                    },
                    {"role": "user", "content": req.raw_jd},
                ],
                tools=_JD_TOOL_SCHEMA,
                tool_choice={
                    "type": "function",
                    "function": {"name": "extract_job_requirements"},
                },
            )
            tool_calls = resp.choices[0].message.tool_calls or []
            if tool_calls:
                args = json.loads(tool_calls[0].function.arguments)
                parsed = JobRequirement(
                    title=req.title or args.get("title") or "未命名岗位",
                    department=req.department or args.get("department") or "技术部",
                    min_education=req.min_education or args.get("min_education") or "本科",
                    required_skills=(
                        req.required_skills
                        if req.required_skills is not None
                        else args.get("required_skills", [])
                    ),
                    preferred_skills=args.get("preferred_skills", []),
                    max_arrival_days=(
                        req.max_arrival_days
                        if req.max_arrival_days is not None
                        else int(args.get("max_arrival_days", 30))
                    ),
                    skill_weight=req.skill_weight,
                    project_weight=req.project_weight,
                    summary=args.get("summary", ""),
                )
                return parsed, "deepseek_live"
        except Exception:
            # 当网络异常或 Key 无效时自动降级到规则解析，确保不阻断 JD 创建
            pass

    return _structure_jd_by_rules(req.raw_jd, req), "rule_fallback"


# ---------------------------------------------------------------------------
# 4. 候选人信息纯 Python 结构化（0 Token）
# ---------------------------------------------------------------------------

_SECTION_HEADERS = {
    "education": re.compile(r"^(?:教育背景|教育经历|学历背景|基本资料与教育|基本信息)\s*[:：]?$"),
    "skills": re.compile(r"^(?:专业技能|技术栈|核心技能|技能清单|掌握技能|个人技能)\s*[:：]?$"),
    "projects": re.compile(r"^(?:项目经历|项目经验|工作经历|实习经历|工作与项目经历)\s*[:：]?$"),
}


def extract_candidate_profile(parse_result: ParseResult) -> CandidateProfile:
    """
    从已解析重排的简历文本中，用纯 Python 规则提取候选人结构化档案（不消耗 LLM Token）。
    """
    text = parse_result.raw_text
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # 1) 提取姓名
    name = "未知候选人"
    name_match = re.search(r"(?:姓名|Name)[:：]\s*([^\s|｜/，,]+)", text)
    if name_match:
        name = name_match.group(1).strip()
    else:
        for ln in lines[:5]:
            if any(k in ln for k in ("虚构演示", "简历", "Resume", "@", "手机")):
                # 若首行包含“林致远（虚构演示...）”则提取中文姓名部分
                m_cn = re.match(r"^([\u4e00-\u9fa5]{2,4})(?:（|\(|\s|$)", ln)
                if m_cn:
                    name = m_cn.group(1)
                    break
                continue
            m_cn = re.match(r"^([\u4e00-\u9fa5]{2,4})(?:\s|[|｜]|$)", ln)
            if m_cn:
                name = m_cn.group(1)
                break

    # 2) 提取手机号与邮箱
    phone_match = re.search(r"(?:\+?86[-\s]?)?(1[3-9]\d[\s-]?\d{4}[\s-]?\d{4})", text)
    phone = normalize_phone(phone_match.group(1)) if phone_match else None

    email_match = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", text)
    email = normalize_email(email_match.group(1)) if email_match else None

    # 3) 提取最高学历
    education: CandidateEducationLevel = "未知"
    for edu in ("博士", "硕士", "本科", "大专"):
        if edu in text:
            education = edu  # 优先级从高到低
            break

    # 4) 提取学校与专业
    school = ""
    school_match = re.search(r"([\u4e00-\u9fa5]{2,16}(?:大学|学院))", text)
    if school_match:
        school = school_match.group(1)

    major = ""
    major_match = re.search(r"(?:专业)[:：]?\s*([^\s|｜，,；;]+)", text)
    if major_match:
        major = major_match.group(1)

    # 5) 提取到岗时间
    arrival_text, arrival_days = _extract_arrival_days_from_text(text)

    # 6) 分节抽取技能栏与项目经历原文
    sections: Dict[str, List[str]] = {"education": [], "skills": [], "projects": [], "other": []}
    current_sec = "other"
    for ln in lines:
        matched_header = None
        for sec_key, pat in _SECTION_HEADERS.items():
            if pat.match(ln):
                matched_header = sec_key
                break
        if matched_header:
            current_sec = matched_header
            continue
        sections[current_sec].append(ln)

    skills_section_text = "\n".join(sections["skills"])
    projects_section_text = "\n".join(sections["projects"])

    # 7) 解析技能栏显式宣称的技能点列表
    skill_source = skills_section_text if skills_section_text else text
    claimed_skills: List[str] = []
    for ln in skill_source.splitlines():
        cleaned = re.sub(r"^[-*•·\d.、\s]+", "", ln).strip()
        if cleaned:
            parts = re.split(r"[、，,;；/|]+", cleaned)
            for p in parts:
                p = p.strip()
                if 2 <= len(p) <= 36 and p not in claimed_skills:
                    claimed_skills.append(p)

    return CandidateProfile(
        name=name,
        phone=phone,
        email=email,
        education=education,
        school=school,
        major=major,
        arrival_time_text=arrival_text,
        arrival_days=arrival_days,
        claimed_skills=claimed_skills[:20],
        skills_section_text=skills_section_text,
        projects_section_text=projects_section_text,
        parse_metadata={
            "file_type": parse_result.file_type,
            "page_count": parse_result.page_count,
            "is_two_column": parse_result.is_two_column,
            "split_x": parse_result.split_x,
            "block_count": parse_result.block_count,
        },
    )
