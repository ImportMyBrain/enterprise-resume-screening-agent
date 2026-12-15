# -*- coding: utf-8 -*-
"""
一键演示与端到端验收脚本（demo.py）。

自动完成以下全流程演示：
1. 生成 3 份明确标注「虚构演示简历，仅供系统测试」的候选人简历 + 1 份二级去重测试简历：
   - 01_林致远_双栏埋坑测试_虚构演示.pdf：使用 fitz 嵌入中文字体生成真正双栏 PDF（且按左右交替
     流顺序写入以测试防错位），技能栏故意写有“精通高并发分布式架构与百万级 QPS 系统调优”，
     但项目经历均为校园 50 人单线程 CRUD；
   - 02_陈思瑶_单栏高匹配_虚构演示.docx：单栏高匹配简历，技能与项目证据完全对应；
   - 03_王明浩_硬性条件不符_虚构演示.md：大专学历、到岗需 60 天且缺核心技能，触发规则漏斗 0-Token 淘汰；
   - 02_陈思瑶_改写版重复投递_虚构演示.md：同手机号/邮箱但不同哈希，用于演示二级去重。
2. 创建并结构化示例岗位 JD。
3. 跑完“PDF 双栏解析（含重排前后对比） → 两级去重校验 → 规则漏斗 → LLM 原文证据核验
   → 标红/分档入库 → HR 人工复核状态更新”全流程，并在终端清晰打印每一步输入输出日志。
"""

import argparse
import sys
from pathlib import Path
from typing import List, Tuple

import fitz  # PyMuPDF
from docx import Document

from config import DEFAULT_DB_PATH, DEMO_RESUME_DIR, has_valid_api_key
from database import DatabaseManager
from models import HRReviewUpdateRequest, JobCreateRequest
from screener import ResumeScreeningAgent

# Windows 终端 UTF-8 兼容，防止中文输出乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# ANSI 高亮颜色（支持标红输出）
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"


def _find_chinese_font() -> str:
    """查找本机可用的中文字体文件，确保 PyMuPDF 生成双栏 PDF 中文清晰可检索。"""
    candidates = [
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\simsun.ttc"),
        Path(r"C:\Windows\Fonts\Deng.ttf"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    raise FileNotFoundError("未在 C:\\Windows\\Fonts 下找到中文字体，无法生成中文双栏演示 PDF。")


def generate_two_column_trap_pdf(output_path: Path) -> Path:
    """
    使用 PyMuPDF (fitz) 生成真正的双栏 PDF 虚构简历。
    特点：
    1. 顶部为跨栏个人信息通栏；
    2. 正文左侧（x: 36..225）为教育背景/到岗时间/专业技能，右侧（x: 255..560）为项目经历；
    3. 故意按“左栏一段 → 右栏一段 → 左栏一段 → 右栏一段”的交叉流顺序写入 PDF，
       以此验证 parser.py 的 bbox 坐标重排能否彻底解决左右栏错位问题；
    4. 技能栏故意埋坑：“精通高并发分布式架构与百万级 QPS 系统调优”，但右侧项目经历仅为
       50 人内测校园书摊和单线程本地脚本，完全未体现高并发。
    """
    font_path = _find_chinese_font()
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)  # A4 尺寸
    page.insert_font(fontname="zhfont", fontfile=font_path)

    # 顶部通栏（跨左右两栏）
    header_rect = fitz.Rect(36, 32, 560, 108)
    page.insert_textbox(
        header_rect,
        (
            "林致远（虚构演示简历，仅供系统测试）\n"
            "求职意向：AI Agent 后端开发工程师 ｜ 手机：13800138001 ｜ 邮箱：lin.zhiyuan.demo@example.com\n"
            "【测试说明】本简历为双栏排版且在技能栏故意埋入未在项目中体现的“高并发”描述"
        ),
        fontname="zhfont",
        fontsize=10.5,
        color=(0.1, 0.1, 0.1),
    )
    page.draw_line(fitz.Point(36, 114), fitz.Point(560, 114), color=(0.6, 0.6, 0.6), width=0.8)
    page.draw_line(fitz.Point(240, 122), fitz.Point(240, 780), color=(0.85, 0.85, 0.85), width=0.6)

    # 故意交错写入左栏与右栏块，模拟真实排版工具导出 PDF 时底层文本流左右错序的情况
    interleaved_blocks: List[Tuple[fitz.Rect, str, float]] = [
        # 左栏块 1：教育背景
        (
            fitz.Rect(36, 128, 226, 235),
            "教育背景\n学校：华东演示理工大学\n学历：本科（2021-2025）\n专业：软件工程\n到岗时间：两周内到岗（14天内）",
            9.5,
        ),
        # 右栏块 1：项目一
        (
            fitz.Rect(256, 128, 560, 320),
            (
                "项目经历\n"
                "项目一：校园二手书交易小助手（课程设计，2024.03 - 2024.06）\n"
                "技术栈：Python、FastAPI、SQLite。\n"
                "负责内容：使用 Python 与 FastAPI 编写商品上架、查询与订单管理 CRUD 接口，"
                "基于 SQLite 存储图书与用户表结构；系统仅在宿舍局域网部署并面向约 50 名同学内测，"
                "采用单进程本地运行，未涉及高并发流量、缓存集群或分布式架构。"
            ),
            9.5,
        ),
        # 左栏块 2：专业技能（故意埋坑）
        (
            fitz.Rect(36, 250, 226, 445),
            (
                "专业技能\n"
                "1. 熟练使用 Python 与 FastAPI 构建 RESTful 后端接口。\n"
                "2. 熟悉 SQLite/MySQL 基础建表与 SQL 查询。\n"
                "3. 了解 LLM 大模型 API 与 Function Calling 调用。\n"
                "4. 精通高并发分布式架构与百万级 QPS 系统调优。"
            ),
            9.5,
        ),
        # 右栏块 2：项目二
        (
            fitz.Rect(256, 338, 560, 520),
            (
                "项目二：个人知识库命令行问答脚本（个人练习，2024.09 - 2024.11）\n"
                "技术栈：Python、OpenAI SDK、SQLite。\n"
                "负责内容：编写单线程 Python 命令行脚本调用 LLM 大模型接口对本地笔记进行问答总结，"
                "并将问答历史写入 SQLite 本地文件保存。全程为单机单用户脚本工具，无并发请求压测或集群部署。"
            ),
            9.5,
        ),
    ]

    for rect, txt, fsize in interleaved_blocks:
        page.insert_textbox(rect, txt, fontname="zhfont", fontsize=fsize, lineheight=1.35)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))
    doc.close()
    return output_path


def generate_high_match_docx(output_path: Path) -> Path:
    """生成单栏高匹配 Word (.docx) 虚构简历，技能与项目经历高度一致。"""
    doc = Document()
    doc.add_heading("陈思瑶（虚构演示简历，仅供系统测试）", level=1)
    doc.add_paragraph(
        "求职意向：AI Agent 后端开发工程师 | 手机：13900139002 | 邮箱：chen.siyao.demo@example.com"
    )

    doc.add_heading("教育背景", level=2)
    doc.add_paragraph("华北演示大学 ｜ 计算机科学与技术专业 ｜ 硕士（2023-2026）｜ 到岗时间：一周内到岗")

    doc.add_heading("专业技能", level=2)
    doc.add_paragraph("1. 熟练掌握 Python、FastAPI 异步 Web 框架，具备完整工程落地经验。")
    doc.add_paragraph("2. 深入掌握 LLM 大模型应用开发、LangChain 与 Function Calling 结构化输出。")
    doc.add_paragraph("3. 熟练使用 SQLite/MySQL 进行表结构设计与索引去重优化。")
    doc.add_paragraph("4. 熟悉异步并发任务编排与接口性能优化。")

    doc.add_heading("项目经历", level=2)
    doc.add_paragraph(
        "项目一：智能工单分诊与知识检索 Agent 平台（2024.05 - 2024.11）\n"
        "使用 Python 与 FastAPI 搭建异步微服务接口，通过 LangChain 与大模型 Function Calling 实现"
        "工单意图抽取、证据片段定位及自动分流；基于 MySQL 与 SQLite 设计工单流水与哈希去重索引，"
        "将人工分诊耗时降低 58%。"
    )
    doc.add_paragraph(
        "项目二：企业内部文档解析与语义质检系统（2024.01 - 2024.04）\n"
        "独立负责 PDF/Word 解析与 LLM 核验流水线开发，利用 SQLite 存储结构化核验记录并引入异步并发队列，"
        "支持单日 3000 份文档稳定质检与异常标红告警。"
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))
    return output_path


def generate_rejected_markdown(output_path: Path) -> Path:
    """生成硬性条件不符的 Markdown 虚构简历（大专学历、到岗 60 天、缺核心技术栈）。"""
    content = """# 王明浩（虚构演示简历，仅供系统测试）

- 手机：13700137003
- 邮箱：wang.minghao.demo@example.com
- 求职意向：AI Agent 后端开发工程师

## 教育背景
- 学历：大专（演示职业技术学院，行政管理专业）
- 到岗时间：2个月内到岗（60天到岗）

## 专业技能
- 熟练使用 Excel、Word、PowerPoint 进行日常行政数据统计与周报撰写。
- 了解基础计算机办公网络维护。

## 项目经历
- 校内活动物资登记台账整理：负责统计社团采购表格与邮件通知分发。
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path


def generate_duplicate_rewrite_markdown(output_path: Path) -> Path:
    """生成陈思瑶的改写版 Markdown 简历（文件哈希不同，但手机号/邮箱相同，用于演示二级去重）。"""
    content = """# 陈思瑶（虚构演示简历 - 改写重复投递测试）

- 手机：+86 139-0013-9002
- 邮箱：CHEN.SIYAO.DEMO@EXAMPLE.COM
- 学历：硕士
- 到岗时间：一周内到岗

## 专业技能
- Python、FastAPI、LLM 大模型与 Function Calling、SQLite/MySQL

## 项目经历
- 使用 Python 与 FastAPI 搭建智能工单分诊 Agent 平台，基于 MySQL 实现去重索引。
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path


def _print_section(title: str) -> None:
    print(f"\n{CYAN}{BOLD}{'=' * 80}{RESET}")
    print(f"{CYAN}{BOLD}▶ {title}{RESET}")
    print(f"{CYAN}{BOLD}{'=' * 80}{RESET}")


def main() -> None:
    parser = argparse.ArgumentParser(description="企业智能简历初筛与人岗匹配 Agent 一键演示脚本")
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="保留已有数据库记录（默认会先重置演示库以保证输出干净可复现）",
    )
    args = parser.parse_args()

    _print_section("第 0 步：环境与运行模式检查")
    live_key_ready = has_valid_api_key()
    if live_key_ready:
        print(f"{GREEN}✔ 检测到有效的 DEEPSEEK_API_KEY，本次将使用 DeepSeek 实时接口执行 JD 结构化与证据核验评分。{RESET}")
    else:
        print(
            f"{YELLOW}⚠ 未检测到 DEEPSEEK_API_KEY（`.env` 当前为空占位）。"
            f"demo.py 将自动启用【离线规则证据核验兜底模式】(llm_mode=offline_fallback) 演示完整链路；\n"
            f"  如需体验 DeepSeek 真实大模型评分，请在 `.env` 中填入 DEEPSEEK_API_KEY 后重新运行。{RESET}"
        )

    db = DatabaseManager(DEFAULT_DB_PATH)
    if not args.keep_db:
        db.reset_db()
        print(f"✔ 已重置本地 SQLite 演示数据库：{DEFAULT_DB_PATH}")

    agent = ResumeScreeningAgent(db=db)

    # ------------------------------------------------------------------
    # 第 1 步：生成 3+1 份虚构演示简历
    # ------------------------------------------------------------------
    _print_section("第 1 步：生成虚构演示简历素材（PDF 双栏 / DOCX 单栏 / MD）")
    pdf_path = generate_two_column_trap_pdf(
        DEMO_RESUME_DIR / "01_林致远_双栏埋坑测试_虚构演示.pdf"
    )
    docx_path = generate_high_match_docx(
        DEMO_RESUME_DIR / "02_陈思瑶_单栏高匹配_虚构演示.docx"
    )
    md_reject_path = generate_rejected_markdown(
        DEMO_RESUME_DIR / "03_王明浩_硬性条件不符_虚构演示.md"
    )
    md_dup_path = generate_duplicate_rewrite_markdown(
        DEMO_RESUME_DIR / "02_陈思瑶_改写版重复投递_虚构演示.md"
    )
    for p in (pdf_path, docx_path, md_reject_path, md_dup_path):
        print(f"  - 已生成：{p.name} ({p.stat().st_size} bytes)")

    # ------------------------------------------------------------------
    # 第 2 步：岗位 JD 输入与结构化
    # ------------------------------------------------------------------
    _print_section("第 2 步：岗位 JD 输入与结构化")
    raw_jd = (
        "招聘岗位：AI Agent 后端开发工程师\n"
        "所属部门：智能效率平台部\n"
        "岗位职责：负责企业级 AI Agent 服务后端开发，基于大模型 Function Calling 与关系型数据库实现业务自动化。\n"
        "任职要求：\n"
        "1. 本科及以上学历，计算机或软件工程相关专业优先；\n"
        "2. 熟练掌握 Python、FastAPI、LLM 大模型/Agent 开发、SQL（SQLite/MySQL）；\n"
        "3. 需在 30 天内到岗（两周内到岗优先）。"
    )
    print("【原始 JD】\n" + raw_jd)
    job, jd_source = agent.create_job(
        JobCreateRequest(
            title="AI Agent 后端开发工程师",
            department="智能效率平台部",
            raw_jd=raw_jd,
            min_education="本科",
            required_skills=["Python", "FastAPI", "LLM/Agent", "SQL/关系型数据库"],
            max_arrival_days=30,
            skill_weight=0.45,
            project_weight=0.55,
            use_llm_for_jd=live_key_ready,
        )
    )
    print(f"\n【结构化结果（来源：{jd_source}，Job ID={job.id}）】")
    print(job.structured_requirements.model_dump_json(indent=2))

    # ------------------------------------------------------------------
    # 第 3 步：依次处理 3 份简历并打印全链路输入输出
    # ------------------------------------------------------------------
    demo_files = [
        ("候选人 A（双栏 PDF + 埋坑高并发测试）", pdf_path),
        ("候选人 B（单栏 DOCX 高匹配测试）", docx_path),
        ("候选人 C（Markdown 硬性条件淘汰测试）", md_reject_path),
    ]

    red_flag_eval_id = None

    for label, fpath in demo_files:
        _print_section(f"第 3 步 · 评估 {label}：{fpath.name}")
        content = fpath.read_bytes()
        result = agent.evaluate_resume_bytes(
            job_id=job.id,
            filename=fpath.name,
            content=content,
            allow_offline_fallback=True,
        )

        # 如果是双栏 PDF，额外展示未重排前的原始流片段 vs bbox 重排后结果
        if result.parse_result and result.parse_result.is_two_column:
            print(
                f"{YELLOW}【PDF 双栏坐标检测】检测到双栏排版！分栏线 split_x = {result.parse_result.split_x} pt，"
                f"共 {result.parse_result.block_count} 个文本块{RESET}"
            )
            print("\n--- [对照] 未重排前的 PDF 原始块顺序（左右栏交错） ---")
            print(result.parse_result.debug_naive_preview[:360])
            print("\n--- [对照] 经 bbox 重排后的干净阅读顺序（先通栏 → 左栏 → 右栏） ---")
            print(result.parse_result.raw_text[:520])

        if result.candidate_profile:
            p = result.candidate_profile
            print(
                f"\n【结构化档案】姓名={p.name} | 学历={p.education} | 手机={p.phone} | "
                f"邮箱={p.email} | 到岗={p.arrival_time_text}({p.arrival_days}天)"
            )

        if result.evaluation:
            ev = result.evaluation
            print(
                f"【规则漏斗初筛】passed={ev.funnel_result.passed} | "
                f"原因：{'；'.join(ev.funnel_result.reasons)}"
            )
            print(
                f"【评分引擎与得分】mode={ev.llm_mode} | 技能={ev.skill_match_score} | "
                f"项目={ev.project_match_score} | 综合={ev.total_score}"
            )
            if ev.skill_verifications:
                print("【原文证据核验明细】")
                for sv in ev.skill_verifications:
                    status_tag = (
                        f"{GREEN}✔ is_verified=True{RESET}"
                        if sv.is_verified
                        else f"{RED}✘ is_verified=False{RESET}"
                    )
                    print(f"  - 技能「{sv.skill}」：宣称={sv.claimed_in_skills_section} | {status_tag}")
                    if sv.evidence_quote:
                        print(f"    原文引用(校验={sv.quote_in_source})：「{sv.evidence_quote}」")
                    else:
                        print(f"    核验说明：{sv.analysis}")

            if ev.has_red_flag:
                red_flag_eval_id = ev.evaluation_id
                print(f"{RED}{BOLD}【红标警告】检测到技能与项目不一致：{RESET}")
                for rf in ev.red_flag_items:
                    print(f"{RED}  ! {rf}{RESET}")

            print(
                f"{BOLD}【最终分档】推荐分档={ev.recommendation_tier} | "
                f"HR 复核状态={ev.hr_review_status}{RESET}"
            )
            print(f"【评分依据】{ev.score_rationale}")

    # ------------------------------------------------------------------
    # 第 4 步：两级去重验证（一级文件哈希 + 二级手机/邮箱）
    # ------------------------------------------------------------------
    _print_section("第 4 步：两级去重拦截验证")
    dup_level1 = agent.evaluate_resume_bytes(
        job_id=job.id,
        filename="重复上传_陈思瑶原件.docx",
        content=docx_path.read_bytes(),
        allow_offline_fallback=True,
    )
    print(f"[一级去重测试] status={dup_level1.status} | {dup_level1.message}")

    dup_level2 = agent.evaluate_resume_bytes(
        job_id=job.id,
        filename=md_dup_path.name,
        content=md_dup_path.read_bytes(),
        allow_offline_fallback=True,
    )
    print(f"[二级去重测试] status={dup_level2.status} | {dup_level2.message}")

    # ------------------------------------------------------------------
    # 第 5 步：HR 人工复核标红简历
    # ------------------------------------------------------------------
    _print_section("第 5 步：HR 人工复核标红记录并输出入库汇总")
    if red_flag_eval_id is not None:
        reviewed = agent.review_evaluation(
            red_flag_eval_id,
            HRReviewUpdateRequest(
                hr_review_status="待进一步沟通",
                hr_reviewer="张敏（HRBP）",
                hr_review_notes="已电话初步沟通，候选人承认“高并发”仅为理论学习，建议转入基础开发池或约技术一面核实。",
            ),
        )
        if reviewed:
            print(
                f"✔ 已更新评估记录 ID={reviewed.evaluation_id}（{reviewed.candidate_name}）复核状态："
                f"{reviewed.hr_review_status} | 复核人：{reviewed.hr_reviewer}"
            )

    print("\n【最终数据库评估汇总表】")
    for ev in db.list_evaluations(job_id=job.id):
        flag_str = f"{RED}是(标红){RESET}" if ev.has_red_flag else "否"
        print(
            f"  ID={ev.evaluation_id} | {ev.candidate_name:<6} | 漏斗={ev.funnel_result.passed} | "
            f"总分={ev.total_score:>5.2f} | 标红={flag_str} | 分档={ev.recommendation_tier:<4} | "
            f"HR状态={ev.hr_review_status}"
        )

    print(
        f"\n{GREEN}{BOLD}✔ 全流程演示完成！接下来可直接执行以下命令启动 Swagger 服务查看线上数据：{RESET}\n"
        f"  uvicorn main:app --reload --port 8000\n"
        f"  浏览器访问：http://127.0.0.1:8000/docs"
    )


if __name__ == "__main__":
    main()
