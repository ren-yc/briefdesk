<div align="center">

# 简报台（Brief Desk）

**Chats in, briefs out.**

本地运行的微信 / QQ 群聊 AI 简报看板：多消息源实时采集、OCR 增强、AI 自动分类、语义去重与同话题合并。

[![CI](https://github.com/ren-yc/briefdesk/actions/workflows/quality-gates.yml/badge.svg?branch=master)](https://github.com/ren-yc/briefdesk/actions/workflows/quality-gates.yml)
[![PyPI](https://img.shields.io/pypi/v/briefdesk.svg)](https://pypi.org/project/briefdesk/)
[![Python](https://img.shields.io/badge/python-%3E%3D3.12-3776ab.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-1B5E41.svg)](https://github.com/ren-yc/briefdesk/blob/master/LICENSE)

[功能概览](#功能概览) · [快速开始](#快速开始) · [配置说明](#配置说明) · [插件与架构](#插件与架构) · [文档与社区](#文档与社区)

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ren-yc/briefdesk/master/docs/assets/preview-dark.png">
  <img alt="简报台主看板界面预览（浅色 / 深色主题自适应）" src="https://raw.githubusercontent.com/ren-yc/briefdesk/master/docs/assets/preview-light.png" width="100%">
</picture>

## 功能概览

简报台将分散在多个微信与 QQ 群聊中的有效通知提炼为可审核、可检索的本地结构化卡片，默认全本地落库运行。

- **多消息源共存**：支持 weflow-server、安装版 WeFlow 与 qqflow-server 任意组合，涵盖微信 4.x 与 QQ NT；启动回填 + 按会话增量轮询 + SSE 实时推送（默认关闭周期轮询，`POLL_INTERVAL_SECONDS > 0` 按间隔补齐）。
- **四阶段处理链**：可选图片 OCR → AI 自动分类 → 语义去重 → 同话题合并；内置 13 类、出厂启用 5 类（活动通知、社团招新、学术、交易、实习），支持在设置中自定义类别与提示词。
- **视觉与脱敏兼顾**：多模态模型支持把 OCR 文本与图片一并送入分类（端点不支持时自动降级纯文本）；调用远端 AI 时默认对群名与发送者名做安装级假名化并在落库前还原。
- **可审核的交互看板**：按类别 / 群聊 / 状态筛选，支持备忘录、忽略、原文上下文、同主体折叠、多时间点徽章、日历视图与本地 RAG 问一问。

> 功能细节、回填窗口、水位重叠容错与类别默认值见文末使用指南。

## 快速开始

装好 Python 3.12+ 与任一消息源、准备好 `AI_API_KEY` 后即可启动，浏览器访问 `http://localhost:3000`。

### 前置条件

- Python >= 3.12
- 任一运行中的消息源：weflow-server、安装版 WeFlow 或 qqflow-server（端口与对应插件见下方配置说明）
- OpenAI 兼容的 AI API Key（环境变量 `AI_API_KEY`）

### 直接安装（推荐普通用户）

不改代码时直接从 PyPI 安装发布版：

```bash
pip install briefdesk
# 可选：启用聊天图片 OCR（rapidocr / onnxruntime，体积较大；不装不影响纯文本消息）
pip install "briefdesk[ocr]"

# 启动服务，浏览器打开 http://localhost:3000
briefdesk
# 或 python -m briefdesk
```

发布版不读取当前目录 `.env`：可在环境变量中提供配置，或启动后直接在网页「设置 → 启动配置 / 密钥区」填写（密钥写入系统钥匙串）。

### 源码安装（开发者）

需要阅读或修改源码时克隆仓库并做可编辑安装：

```bash
git clone https://github.com/ren-yc/briefdesk.git
cd briefdesk
pip install -e .          # 可选图片 OCR：pip install -e ".[ocr]"

# 复制配置模板并填入必填项（Windows 使用 copy .env.example .env）
cp .env.example .env
python main.py
```

## 配置说明

源码模式通过项目根目录 `.env` 读取配置，发布版通过环境变量或设置页读取，未填写项使用默认值；敏感密钥统一优先走系统钥匙串。

| 消息源插件 | 适用客户端与默认端口 | 必填配置项 |
|---|---|---|
| `weflow` | weflow-server（微信 4.x，`:5033`） | `WEFLOW_API_TOKEN`、`WEFLOW_WXID`、`WEFLOW_DB_KEYS` |
| `weflow-legacy` | 安装版 WeFlow 客户端（`:5031`） | `WEFLOW_LEGACY_API_TOKEN` |
| `qqflow` | qqflow-server（QQ NT，`:5032`） | `QQFLOW_API_TOKEN`、`QQFLOW_QQ`、`QQFLOW_KEY` |

开始使用只需确认三件事：

1. 填写通用必填项 `AI_API_KEY`；若默认模型 `AI_MODEL=deepseek-v4-flash` 在你的 OpenAI 兼容服务上不存在，请改为实际可用模型名（如 `deepseek-chat`、`qwen-turbo`）。
2. 按上表补齐所选消息源的必填配置项（`WEFLOW_DB_KEYS` 填入一份完整 JSON 映射即可，超长时系统自动分片存钥匙串；三个消息源插件缺任一必填项都会自动禁用对应插件）。
3. 消息源属于可选插件，通过 `PLUGINS` JSON 数组（如 `PLUGINS=["weflow","qqflow"]`）或网页「设置 → 插件」面板逐个启用。

> 全部环境变量清单与逐项说明见[配置模板（.env.example）](https://github.com/ren-yc/briefdesk/blob/master/.env.example)与使用指南。

## 插件与架构

简报台采用「核心骨架 + 可插拔扩展」架构，本体仅保留存储、管道骨架、HTTP 与状态总线，不直接依赖任何具体插件实现。

<p align="center">
  <img alt="简报台核心架构数据流" src="https://raw.githubusercontent.com/ren-yc/briefdesk/master/docs/assets/architecture.svg" width="100%">
</p>

- **插件编排**：打包插件通过 `entry points` 注册、开发期插件放在 `PLUGIN_PATH` 目录；`PluginManager` 负责发现、依赖拓扑排序、`conflicts` 互斥冲突与生命周期隔离（非必选插件失败仅自禁用，`PLUGINS_REQUIRED` 名单内失败中止启动）。
- **技术栈**：后端为 Python + FastAPI + uvicorn + httpx + SQLite（aiosqlite 异步 WAL），AI 接口兼容 OpenAI SDK，前端为无构建的原生 HTML / CSS / JavaScript。

## 文档与社区

按场景进入对应文档，或在社区频道交流使用体验与插件开发。

| 场景 | 入口 |
|---|---|
| 安装、首次使用向导、设置与排错 | [使用指南（USAGE.md）][usage] |
| 模块职责、数据流、DB Schema 与设计陷阱 | [架构文档（architecture.md）][arch] |
| 编写第三方消息源 / 管道 / Web 插件 | [插件开发指南（plugin-dev.md）][plugin-dev] |
| 版本变更记录 | [更新日志（CHANGELOG.md）][changelog] |
| 参与开发、提交 PR 与社区规范 | [贡献指南][contributing] · [行为准则][coc] |
| 使用交流、模型配置分享与问题讨论 | [Discussions][discussions] · [Issues][issues] |
| 依赖清单与私密漏洞报告 | [pyproject.toml][pyproject] · [安全策略][security] |

[usage]: https://github.com/ren-yc/briefdesk/blob/master/USAGE.md
[arch]: https://github.com/ren-yc/briefdesk/blob/master/docs/architecture.md
[plugin-dev]: https://github.com/ren-yc/briefdesk/blob/master/docs/plugin-dev.md
[changelog]: https://github.com/ren-yc/briefdesk/blob/master/CHANGELOG.md
[contributing]: https://github.com/ren-yc/briefdesk/blob/master/CONTRIBUTING.md
[coc]: https://github.com/ren-yc/briefdesk/blob/master/CODE_OF_CONDUCT.md
[discussions]: https://github.com/ren-yc/briefdesk/discussions
[issues]: https://github.com/ren-yc/briefdesk/issues
[pyproject]: https://github.com/ren-yc/briefdesk/blob/master/pyproject.toml
[security]: https://github.com/ren-yc/briefdesk/blob/master/.github/SECURITY.md

本项目基于 [MIT License](https://github.com/ren-yc/briefdesk/blob/master/LICENSE) 开源。
