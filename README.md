# 企业智能简历初筛与人岗匹配 Agent（MVP）

一个可直接在 5 分钟内本地启动与演示的轻量级智能招聘初筛 Agent 系统。覆盖**岗位 JD 结构化 → 多格式简历解析（含 PDF 双栏 `bbox` 坐标重排）→ 两级防重复投递校验 → 纯 Python 硬性条件漏斗（0 Token）→ DeepSeek Function Calling 原文证据核验评分 → 自动标红与 HR 人工复核**全流程。

---

## 1. 五分钟快速启动

### 第一步：安装依赖（推荐 Python 3.8+）
在项目根目录 `企业智能简历初筛与人岗匹配Agent/` 下执行：
```powershell
pip install -r requirements.txt
```

### 第二步：配置 DeepSeek API Key
打开项目根目录下的 `.env` 文件，将你的密钥填入 `DEEPSEEK_API_KEY=` 之后（或直接设置同名系统环境变量）：
```ini
DEEPSEEK_API_KEY=sk-你的真实密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
SQLITE_DB_PATH=resume_agent.db
```
> **说明**：若 `.env` 中的 `DEEPSEEK_API_KEY` 暂未填写，一键演示脚本 `demo.py` 会自动以诚实透明的**离线规则兜底模式（`offline_fallback`）**运行完整演示链路；配置有效 Key 后则自动切换为 DeepSeek `deepseek-chat` 实时 Function Calling 评分。

### 第三步：运行一键全流程演示脚本
```powershell
python demo.py
```
运行后将自动生成 3 份明确标注「虚构演示」的测试简历（含双栏 PDF、单栏 DOCX、淘汰级 MD）以及 1 份改写版重复投递 MD，并完整跑通解析、去重、漏斗、评分、入库与 HR 复核全流程。

### 第四步：启动 FastAPI 服务并通过 Swagger 演示
```powershell
uvicorn main:app --reload --port 8000
```
启动后打开浏览器访问 Swagger UI：[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)，即可交互式测试创建岗位、上传简历评估、筛选标红记录与 HR 人工复核等接口。

---

## 2. 项目目录结构

```text
企业智能简历初筛与人岗匹配Agent/
├── .env                  # 本地环境变量配置（API Key 默认留空）
├── .env.example          # 环境变量配置示例
├── .gitignore            # Git 忽略清单
├── requirements.txt      # Python 依赖清单
├── schema.sql            # 生产参考用 MySQL 8.0 建表 DDL 脚本
├── config.py             # 路径与 DeepSeek 环境变量加载
├── models.py             # Pydantic v2 严格数据结构定义
├── database.py           # 本地 SQLite 存储与两级去重逻辑
├── parser.py             # PDF 双栏 bbox 重排、DOCX/MD 解析、JD 与候选人结构化
├── screener.py           # 硬性条件漏斗初筛、DeepSeek Function Calling 证据核验与 Agent 编排
├── main.py               # FastAPI 服务接口与 Swagger 文档定义
├── demo.py               # 一键生成虚构简历并跑通全流程的验收脚本
├── demo_resumes/         # 运行 demo.py 后生成的虚构测试简历目录
├── 测试报告.md           # 本地全链路与样例简历实测报告
└── README.md             # 项目说明文档
```

---

## 3. 完整业务数据流

```text
[1. 岗位 JD 输入]
       │
       ▼ (DeepSeek Function Calling / 规则兜底)
[2. JobRequirement 结构化入库 (jobs)]
       │
       ▼ (上传 .pdf / .docx / .md)
[3. 一级去重：文件 SHA-256 哈希精确比对] ── 命中 ──▶ 拦截返回 duplicate_blocked
       │ 未命中
       ▼
[4. 多格式简历解析 (parser.py)]
       ├─ PDF：PyMuPDF 按 bbox 坐标检测 split_x，按“通栏→左栏→右栏”重排
       ├─ DOCX：python-docx 按文档真实顺序提取段落与表格
       └─ MD：自动识别编码并清理格式标记，保留原句
       │
       ▼ (纯 Python 0-Token 结构化)
[5. CandidateProfile 抽取 + 二级去重（规范化手机号 / 邮箱唯一性校验）] ── 命中 ──▶ 拦截返回
       │ 未命中，写入 candidates 表
       ▼
[6. 硬性条件规则漏斗 (run_hard_funnel，0 Token)]
       ├─ 校验：最低学历 / 核心技能关键词 / 最晚到岗天数
       └─ 不达标 ──▶ 直接分档「淘汰」并入库（跳过 LLM，节省 Token）
       │ 通过
       ▼
[7. DeepSeek Function Calling 分维度打分与原文证据核验]
       ├─ 强制输出每项技能的 is_verified + evidence_quote（原文逐字引用）
       ├─ Python 二次校验引用是否真实存在于简历原文
       └─ 技能栏宣称但项目经历未体现 ──▶ 触发标红 (has_red_flag=True) → 强制「人工复核 / 待复核」
       │
       ▼
[8. 评估结果入库 (evaluations) → HR 通过 PATCH 接口人工复核更新状态]
```

---

## 4. 关键模块与函数说明

| 模块 | 关键类 / 函数 | 核心职责 |
| :--- | :--- | :--- |
| `parser.py` | `_detect_split_x()` / `_reorder_page_blocks()` / `parse_pdf_with_layout()` | 扫描 PDF 页面垂直空隙计算分栏线 `split_x`，将文本块分为通栏、左栏、右栏并分段重排，彻底避免双栏文字左右串行错位。 |
| `parser.py` | `structure_job_description()` / `extract_candidate_profile()` | 将原始 JD 解析为 `JobRequirement`；纯 Python 从简历原文抽取姓名、手机、邮箱、学历、到岗天数、技能栏与项目分段。 |
| `database.py` | `check_level1_file_hash()` / `check_level2_contact_identity()` | 实现“文件 SHA-256 哈希”与“规范化手机号/邮箱”两级去重。 |
| `screener.py` | `run_hard_funnel()` | 纯 Python 规则漏斗，不达标简历直接淘汰，零大模型开销。 |
| `screener.py` | `score_and_verify()` / `verify_quote_in_source()` | 调用 DeepSeek `tool_choice` 强制返回逐项技能证据引用，Python 侧二次校验引用真实性并按权重计分、标红流转。 |
| `main.py` | `/api/jobs`、`/api/jobs/{job_id}/evaluate`、`/api/evaluations/{id}/review` | FastAPI 接口，配合 `/docs` 完成岗位创建、简历上传评估及 HR 复核全演示。 |

---

## 5. 当前未实现的功能与已知局限

本仓库定位为 **5 分钟可运行验证的 MVP**，以下能力当前尚未实现（未在代码或文档中虚构完成）：
1. **无独立前端页面**：当前通过 FastAPI 自带 Swagger UI（`/docs`）完成接口操作，未开发 React/Vue 管理后台。
2. **暂不支持纯图片/扫描版 PDF OCR**：`parser.py` 基于 PyMuPDF 提取矢量文本层与 `bbox` 坐标；若是纯扫描件图片 PDF，需后续接入 OCR 引擎。
3. **未接入实时 MySQL 连接驱动**：本地直接运行使用内置 `sqlite3`；`schema.sql` 提供了生产环境 MySQL 8.0 建表脚本，实际迁移到 MySQL 时需补充 SQLAlchemy/PyMySQL 适配层。
4. **未包含批量异步队列与压测报告**：当前为单请求同步/异步接口处理，未引入 Celery/Redis 任务队列，也未进行并发性能压测。
5. **未做多租户鉴权与简历原件对象存储**：当前接口无登录认证，简历原文保存于数据库 `raw_text` 字段，未接入 MinIO/OSS 等外部存储。

---

## 6. 实测报告

完整的本地端到端演示、FastAPI 接口回归与虚构样例实跑明细请见：[测试报告.md](./测试报告.md)。
