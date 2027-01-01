# ophios-design-archive

Ophios（玄逸）人格与情绪系统设计历史档案。

## 目录结构

- `design-archive/`：系统设计档案网页源文件
  - `rounds.json`：各轮指令与回复（第 8–19 轮 + 冻结后附 1–6）
  - `build.py`：静态页面构建脚本（生成 `site/index.html`、`site/designs.txt`）
  - `instruction_r*.txt`：各轮指令原文
  - `site/index.html`、`site/designs.txt`：构建产物
- `design-history/`：第 4–19 轮设计修订稿原文
- `reports/`：Phase 2 实施准备报告、阶段 1 / 阶段 2 实施报告、阶段 2 修订报告与下一阶段接入准备说明
- `phase2/`：Phase 2 情绪系统源码
  - `emotion.py`：纯函数与可注入编排
  - `emotion_store.py`：SQLite 单连接三 key 原子事务实现
  - `tests/test_emotion.py`：T1–T156 验收测试
  - `tests/test_sqlite_store.py`：SQLite 事务、故障注入与并发测试

## 当前基线

- 设计冻结基线：第十九轮设计修订稿（最终确认版）
- Phase 2 阶段 1、阶段 2 已完成；阶段 2 于 2027-01-02 通过 ChatGPT 复审，正式基线为 commit `11270ca`（tag `phase2-stage2-approved-20270102`）。
- 均未接入聊天入口、未启用线上情绪调用、未操作线上数据库、未部署。
- 线上展示页：https://ophios.top/designs.html

## 下一阶段准备

- `reports/Ophios情绪系统_Phase2下一阶段接入准备说明_20270102.txt`：仅技术准备与风险分析，不构成接入授权。

## 测试

```
cd phase2
python3 -m pytest -q tests/test_emotion.py tests/test_sqlite_store.py
```
