# 贡献指南

感谢参与简报台（Brief Desk）的开发与改进！本文给出人类贡献者的最短上手路径；完整协作纪律、依赖锁文件维护与文档排版规则见 [AGENTS.md](AGENTS.md)，架构事实以 [docs/architecture.md](docs/architecture.md) 为单一来源。

## 开发环境

克隆仓库后以可编辑模式安装开发依赖，建议同时安装本地 git 钩子以便提交前自动拦截敏感信息与格式问题。

```bash
git clone https://github.com/ren-yc/briefdesk.git
cd briefdesk
pip install -e ".[dev]"
# 如需测试 OCR 插件，可改为：pip install -e ".[dev,ocr]"

# 可选（推荐，Windows）：安装 pre-commit 与 commit-msg 本地钩子
powershell -ExecutionPolicy Bypass -File scripts/install-hooks.ps1
```

## 分支与提交规范

请基于最新 `master` 新开功能或修复分支提 Pull Request，不要在默认分支直接提交未走门禁的改动。

- **提交信息与 PR 标题**：使用 Conventional Commits 格式（英文 `type(scope)` + 中文 `subject`），例如 `feat(ui): 支持卡片列表按群聊分组` 或 `fix(rag): 修复空索引恢复时的状态回报`。
- **禁止编号引用**：代码注释、文档与提交信息中不得出现指向仓外审查报告或计划材料的编号与批次号，应直接说明原因与失败模式。
- **架构同步义务**：涉及插件槽位、数据库 Schema、HTTP 路由、环境变量或跨模块契约变化时，须同步更新 `docs/architecture.md` 对应小节。
- **行为准则**：所有贡献与讨论须遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## 提交前检查

提交前请在本地确保核心质量门禁全部通过（含空白、类型、测试与打包边界校验）。

```bash
python -m ruff check briefdesk/ tests/
python -m mypy briefdesk/ tests/
python -m pytest tests/
git diff --check
git diff --check 4b825dc642cb6eb9a060e54bf8d69288fbee4904..HEAD
```

若改动涉及打包配置、依赖、前端静态资源或 `vendor/`，还需在清空 `dist/` 与 `build/` 后额外验证构建产物：

```bash
python -m build --wheel
python -m twine check dist/*
python scripts/sdist_check.py
```

## 隐私与脱敏红线

本项目用于处理真实群聊消息，任何提交、测试夹具、截图、issue 与 PR 中都严禁包含真实聊天记录、手机号、QQ / 微信 ID、地址、Token 或 API Key。

- 测试与示例一律使用虚构数据，密钥统一使用 `<your-api-key>` 类占位符；
- 禁止提交 `.env`、`.env.*.local`、`*.sqlite` 与日志导出文件；
- 发现可能涉及凭据或真实数据的安全漏洞时，请勿公开提交 issue，按[安全策略](.github/SECURITY.md)通过 GitHub 私密漏洞报告上报。

## 编写插件与获取帮助

如果你想为简报台新增消息源、管道阶段或 Web 扩展，请先阅读 [briefdesk 插件开发指南](docs/plugin-dev.md)；日常使用咨询与配置分享欢迎前往 [GitHub Discussions](https://github.com/ren-yc/briefdesk/discussions)。
