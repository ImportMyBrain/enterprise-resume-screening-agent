-- ============================================================================
-- 企业智能简历初筛与人岗匹配 Agent — MySQL 8.0 参考建表脚本
-- 说明：本地 MVP 默认使用内置 SQLite 运行；本文件提供等效的生产级 MySQL 8.0 DDL 供迁移参考。
-- 字符集：utf8mb4（支持完整中文与 Emoji），存储引擎：InnoDB。
-- ============================================================================

CREATE DATABASE IF NOT EXISTS resume_screening_agent
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE resume_screening_agent;

-- 1. 岗位表（jobs）
-- 存储岗位原始 JD、结构化后的硬性门槛（学历、核心技能、最晚到岗天数）与评分权重。
CREATE TABLE IF NOT EXISTS jobs (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '岗位主键 ID',
  title VARCHAR(128) NOT NULL COMMENT '岗位名称',
  department VARCHAR(64) NOT NULL DEFAULT '未指定部门' COMMENT '所属部门',
  raw_jd TEXT NOT NULL COMMENT '原始岗位 JD 文本',
  structured_requirements JSON NOT NULL COMMENT '结构化岗位要求 JSON（JobRequirement）',
  min_education VARCHAR(16) NOT NULL DEFAULT '本科' COMMENT '最低学历要求：不限/大专/本科/硕士/博士',
  required_skills JSON NOT NULL COMMENT '核心必备技能列表 JSON',
  max_arrival_days INT NOT NULL DEFAULT 30 COMMENT '允许最晚到岗天数（0 表示不限）',
  skill_weight DECIMAL(4, 2) NOT NULL DEFAULT 0.45 COMMENT '技能匹配度权重（0~1）',
  project_weight DECIMAL(4, 2) NOT NULL DEFAULT 0.55 COMMENT '项目匹配度权重（0~1）',
  status VARCHAR(32) NOT NULL DEFAULT '招聘中' COMMENT '岗位状态：招聘中/已暂停/已关闭',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  KEY idx_jobs_status (status),
  KEY idx_jobs_title (title)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='岗位需求与结构化配置表';

-- 2. 候选人表（candidates）
-- 承担两级去重约束：
--   一级去重：file_hash 唯一索引，拦截完全相同的简历文件重复投递；
--   二级去重：phone_normalized / email_normalized 唯一索引，拦截同一人换格式/改写文件重复投递。
CREATE TABLE IF NOT EXISTS candidates (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '候选人主键 ID',
  name VARCHAR(64) NOT NULL COMMENT '候选人姓名',
  phone_normalized VARCHAR(32) NULL COMMENT '规范化手机号（去空格横线及 +86）',
  email_normalized VARCHAR(128) NULL COMMENT '规范化邮箱（全小写）',
  education VARCHAR(16) NOT NULL DEFAULT '未知' COMMENT '最高学历：未知/大专/本科/硕士/博士',
  school VARCHAR(128) NOT NULL DEFAULT '' COMMENT '毕业院校',
  major VARCHAR(128) NOT NULL DEFAULT '' COMMENT '所学专业',
  arrival_time_text VARCHAR(64) NOT NULL DEFAULT '' COMMENT '原文到岗时间描述',
  arrival_days INT NULL COMMENT '归一化到岗天数',
  source_filename VARCHAR(255) NOT NULL COMMENT '上传的原始文件名',
  file_type VARCHAR(16) NOT NULL COMMENT '文件类型：pdf/docx/md',
  file_hash CHAR(64) NOT NULL COMMENT '简历文件 SHA-256 哈希（一级去重）',
  raw_text LONGTEXT NOT NULL COMMENT '解析并经版面重排后的完整简历文本',
  structured_profile JSON NOT NULL COMMENT '候选人结构化档案 JSON（CandidateProfile）',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '建档时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_candidates_file_hash (file_hash),
  UNIQUE KEY uk_candidates_phone (phone_normalized),
  UNIQUE KEY uk_candidates_email (email_normalized),
  KEY idx_candidates_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='候选人主档与两级去重表';

-- 3. 评估记录表（evaluations）
-- 记录硬性条件漏斗结论、大模型分维度打分、原文证据核验、标红标记、推荐分档与 HR 人工复核状态。
CREATE TABLE IF NOT EXISTS evaluations (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '评估记录主键 ID',
  job_id BIGINT UNSIGNED NOT NULL COMMENT '关联岗位 ID',
  candidate_id BIGINT UNSIGNED NOT NULL COMMENT '关联候选人 ID',
  funnel_passed TINYINT(1) NOT NULL COMMENT '是否通过硬性条件漏斗：1通过/0淘汰',
  funnel_reasons JSON NOT NULL COMMENT '漏斗初筛原因列表 JSON',
  llm_mode VARCHAR(32) NOT NULL COMMENT '评分引擎模式：deepseek_live/offline_fallback/skipped_by_funnel',
  skill_match_score DECIMAL(5, 2) NOT NULL DEFAULT 0.00 COMMENT '技能匹配度（0~100）',
  project_match_score DECIMAL(5, 2) NOT NULL DEFAULT 0.00 COMMENT '项目匹配度（0~100）',
  total_score DECIMAL(5, 2) NOT NULL DEFAULT 0.00 COMMENT '加权综合得分（0~100）',
  skill_verifications JSON NOT NULL COMMENT '核心技能原文证据核验明细 JSON（含 is_verified 与 evidence_quote）',
  has_red_flag TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否触发技能与项目不一致标红：1是/0否',
  red_flag_items JSON NOT NULL COMMENT '标红项摘要列表 JSON',
  score_rationale TEXT NOT NULL COMMENT '评分依据与综合评语',
  recommendation_tier VARCHAR(32) NOT NULL COMMENT '推荐分档：强烈推荐/建议面试/人工复核/淘汰',
  hr_review_status VARCHAR(32) NOT NULL DEFAULT '无需复核' COMMENT 'HR 人工复核状态：无需复核/待复核/复核通过-安排面试/复核拒绝-淘汰/待进一步沟通',
  hr_reviewer VARCHAR(64) NULL COMMENT 'HR 复核人姓名',
  hr_review_notes TEXT NULL COMMENT 'HR 复核备注',
  hr_reviewed_at DATETIME NULL COMMENT 'HR 复核时间',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '评估创建时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '评估更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_evaluations_job_candidate (job_id, candidate_id),
  KEY idx_evaluations_tier (recommendation_tier),
  KEY idx_evaluations_hr_status (hr_review_status),
  KEY idx_evaluations_red_flag (has_red_flag),
  CONSTRAINT fk_evaluations_job FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE CASCADE,
  CONSTRAINT fk_evaluations_candidate FOREIGN KEY (candidate_id) REFERENCES candidates (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='人岗匹配评估与 HR 复核记录表';
