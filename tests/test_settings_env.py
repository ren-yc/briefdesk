"""启动配置面板测试：暂存存储层 / 解析优先级 / /api/settings/env 与密钥路由。

- 存储层：BRIEFDESK_SETTINGS_FILE 显式路径、读写/删键/整文件移除、来源判定
- 优先级链：暂存文件 > .env > 默认（pydantic-settings 多文件后加载优先）
- 路由：GET 元数据/暂存/来源/插件开关数据；PUT 白名单/类型校验/插件依赖
  互斥复检（409）/原子写/null 恢复；POST/DELETE 密钥（fake keyring 隔离
  真实凭据管理器）
- 前端守卫：index.html 面板与 app.js 端点引用不漂移
"""

import json
import os
import re
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import patch

import keyring
from keyring.backend import KeyringBackend
from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict
from starlette.testclient import TestClient

import briefdesk.server as srv
from briefdesk import paths, settings_env
from briefdesk.config import Settings
from briefdesk.server import routes_settings_env as settings_routes
from briefdesk.settings_base import KeyringSettingsBase
from briefdesk.settings_env import (
    SOURCE_DOTENV,
    SOURCE_OVERRIDE,
    StagedReadError,
    field_env_key,
    get_settings_file,
    read_staged,
    resolve_alias_layers,
    source_of,
    write_staged,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def _env_without(*names: str):
    """临时移除指定环境变量（用例内断言来源判定时排除宿主环境干扰）。"""
    saved = {name: os.environ.pop(name, None) for name in names}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

_VALID_SECRET = "sk-abcdef" + "1234567890abcdef1234567890"


class FakeKeyringBackend(KeyringBackend):
    """内存版 keyring backend（keyring.set_keyring 校验须为 KeyringBackend 实例）。"""

    priority = 10

    def __init__(self) -> None:
        super().__init__()
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self._store:
            raise keyring.errors.PasswordDeleteError(
                f"No password for {service}/{username}"
            )
        del self._store[(service, username)]


class StagedFileTestCase(unittest.TestCase):
    """基类：staged 文件指向临时目录 + fake keyring（用例级隔离）。"""

    _prev_keyring: KeyringBackend | None = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.staged_path = Path(self._tmp.name) / "settings.env"
        self._env_patch = patch.dict(
            os.environ, {"BRIEFDESK_SETTINGS_FILE": str(self.staged_path)}
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        try:
            self._prev_keyring = keyring.get_keyring()
        except keyring.errors.NoKeyringError:
            self._prev_keyring = None
        keyring.set_keyring(FakeKeyringBackend())  # type: ignore[arg-type]
        self.addCleanup(self._restore_keyring)

    def _restore_keyring(self) -> None:
        if self._prev_keyring is not None:
            keyring.set_keyring(self._prev_keyring)
        else:
            keyring.set_keyring(keyring.backends.fail.Keyring())


class SettingsFileTest(StagedFileTestCase):
    def test_explicit_env_override_file_path(self) -> None:
        self.assertEqual(get_settings_file(), self.staged_path)

    def test_default_path_delegates_to_paths(self) -> None:
        """无覆盖变量时与 paths.settings_file() 同源（平台目录口径只在 paths 一处）。"""
        with _env_without("BRIEFDESK_SETTINGS_FILE"):
            self.assertEqual(get_settings_file(), paths.settings_file())
            self.assertEqual(get_settings_file(), paths.user_config_dir() / "settings.env")

    def test_write_read_roundtrip_and_delete_key(self) -> None:
        write_staged({"LOG_LEVEL": "DEBUG", "SERVER_PORT": "3001"})
        self.assertEqual(
            read_staged(), {"LOG_LEVEL": "DEBUG", "SERVER_PORT": "3001"}
        )
        write_staged({"LOG_LEVEL": None})
        self.assertEqual(read_staged(), {"SERVER_PORT": "3001"})

    def test_removing_all_keys_deletes_file(self) -> None:
        write_staged({"LOG_LEVEL": "DEBUG"})
        write_staged({"LOG_LEVEL": None})
        self.assertFalse(self.staged_path.exists())

    def test_write_keeps_existing_keys(self) -> None:
        write_staged({"LOG_LEVEL": "DEBUG"})
        write_staged({"SERVER_PORT": "3001"})
        self.assertEqual(
            read_staged(), {"LOG_LEVEL": "DEBUG", "SERVER_PORT": "3001"}
        )

    def test_write_value_containing_equals_sign(self) -> None:
        write_staged({"DB_PATH": r"C:\data\app.db?x=1"})
        self.assertEqual(read_staged()["DB_PATH"], r"C:\data\app.db?x=1")

    def test_write_rejects_newline_value_and_keeps_file(self) -> None:
        """写入前断言拒绝换行值：防 KEY=VALUE 行格式被注入
        伪配置行（含密钥名）；失败时原文件保持不变。"""
        write_staged({"LOG_LEVEL": "DEBUG"})
        with self.assertRaises(ValueError):
            write_staged({"LOG_LEVEL": "DEBUG\nAI_API_KEY=sk-evil"})
        self.assertEqual(read_staged(), {"LOG_LEVEL": "DEBUG"})

    def test_write_staged_cleans_tmp_on_failure(self) -> None:
        # 写入/替换失败时残留 .tmp 必须被清理，原文件保持不变
        write_staged({"LOG_LEVEL": "DEBUG"})
        tmp_path = self.staged_path.parent / (self.staged_path.name + ".tmp")
        with (
            patch.object(settings_env.os, "replace", side_effect=OSError("boom")),
            self.assertRaises(OSError),
        ):
            write_staged({"LOG_LEVEL": "INFO"})
        self.assertFalse(tmp_path.exists())
        self.assertEqual(read_staged(), {"LOG_LEVEL": "DEBUG"})

    def test_source_of_priority(self) -> None:
        # 环境变量 > 项目 .env > override（暂存文件）> default
        with tempfile.TemporaryDirectory() as d:
            env_root = Path(d)
            project = env_root / ".env"
            project.write_text(
                "POLL_OVERLAP_SECONDS=99\nLOG_LEVEL=INFO\n", encoding="utf-8"
            )
            with _env_without(
                "LOG_LEVEL", "SERVER_PORT", "IGNORE_SELF", "POLL_OVERLAP_SECONDS"
            ), patch.object(paths, "project_dotenv_path", return_value=project):
                self.assertEqual(source_of("SERVER_PORT"), "default")
                write_staged({"SERVER_PORT": "3001"})
                self.assertEqual(source_of("SERVER_PORT"), "override")
                with patch.dict(os.environ, {"IGNORE_SELF": "false"}):
                    self.assertEqual(source_of("IGNORE_SELF"), "env")
                write_staged({"IGNORE_SELF": "true"})
                with patch.dict(os.environ, {"IGNORE_SELF": "false"}):
                    self.assertEqual(source_of("IGNORE_SELF"), "env")
                self.assertEqual(source_of("POLL_OVERLAP_SECONDS"), "dotenv")
                # 项目 .env 高于暂存：同名键在暂存里也写了，来源仍报 dotenv
                write_staged({"LOG_LEVEL": "DEBUG"})
                self.assertEqual(source_of("LOG_LEVEL"), "dotenv")


class PriorityChainTest(unittest.TestCase):
    def test_staged_file_beats_dotenv_and_env_beats_staged(self) -> None:
        # 暂存文件（后加载）优先于 .env；环境变量优先于暂存文件
        # 排除宿主环境 LOG_LEVEL 干扰（本地可能预置该变量）
        with _env_without("LOG_LEVEL"), tempfile.TemporaryDirectory() as d:
            root = Path(d)
            env_a = root / "a.env"
            env_b = root / "b.env"
            env_a.write_text("LOG_LEVEL=INFO\nSERVER_PORT=3001\n", encoding="utf-8")
            env_b.write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")
            settings = Settings(_env_file=[env_a, env_b])
            self.assertEqual(settings.log_level, "DEBUG")
            self.assertEqual(settings.server_port, 3001)  # 未暂存 → 下层生效
            with patch.dict(os.environ, {"LOG_LEVEL": "WARNING"}):
                settings2 = Settings(_env_file=[env_a, env_b])
                self.assertEqual(settings2.log_level, "WARNING")


class ReasoningEffortConfigTest(unittest.TestCase):
    """推理强度的取值校验：非法值在配置加载期即报错，而不是静默按 auto 处理。"""

    def test_invalid_value_rejected_at_load(self) -> None:
        from pydantic import ValidationError

        from briefdesk.config import Settings

        with self.assertRaises(ValidationError):
            Settings(_env_file=[], AI_REASONING_EFFORT="bogus")


class PseudonymizeNamesConfigTest(unittest.TestCase):
    """出站化名开关的取值校验：空白与默认同义，非法值在启动期报错。

    空串必须被接受：设置页把该项清空后暂存文件里就是 `AI_PSEUDONYMIZE_NAMES=`，
    若启动期把它当非法值，"保存成功、重启失败" 就会出现在一个只是清空了输入的
    配置上。反过来 `AUTO`/`maybe` 必须响亮失败——静默按 auto 处理会让用户以为
    off 已生效，而真名仍会被改写后送出（或反之）。
    """

    def test_blank_value_means_auto(self) -> None:
        from briefdesk.config import Settings

        self.assertEqual(
            Settings(_env_file=[], AI_PSEUDONYMIZE_NAMES="").ai_pseudonymize_names,
            "auto",
        )
        # 默认值直接读模型声明：零参构造会叠加宿主环境/暂存层，断言它等于
        # auto 只是在断言本机没有配过这一项。
        field = Settings.model_fields["ai_pseudonymize_names"]
        self.assertEqual(field.default, "auto")

    def test_explicit_values_pass_through(self) -> None:
        from briefdesk.config import Settings

        for value in ("auto", "on", "off"):
            self.assertEqual(
                Settings(_env_file=[], AI_PSEUDONYMIZE_NAMES=value).ai_pseudonymize_names,
                value,
            )

    def test_invalid_value_rejected_at_load(self) -> None:
        from pydantic import ValidationError

        from briefdesk.config import Settings

        # 不做大小写归一：AUTO 与拼错同属一类，静默接受会掩盖真实意图
        for value in ("AUTO", "maybe"):
            with self.assertRaises(ValidationError):
                Settings(_env_file=[], AI_PSEUDONYMIZE_NAMES=value)


class EnvRoutesTest(StagedFileTestCase):
    def test_context_thresholds_stage_restore_and_reject_nonfinite(self) -> None:
        res = self.client.put("/api/settings/env", json={"items": {
            "CONTEXT_SHADOW_ENABLED": "true", "CONTEXT_RECALL_THRESHOLD": "0.4",
            "CONTEXT_ATTACH_THRESHOLD": "0.5"}})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged()["CONTEXT_RECALL_THRESHOLD"], "0.4")
        for key in ("CONTEXT_RECALL_THRESHOLD", "CONTEXT_ATTACH_THRESHOLD"):
            for value in ("NaN", "Infinity", "-Infinity", 1.1, -1.1):
                res = self.client.put("/api/settings/env", json={"items": {key: value}})
                self.assertEqual(res.status_code, 422)
        res = self.client.put("/api/settings/env", json={"items": {
            "CONTEXT_SHADOW_ENABLED": None, "CONTEXT_RECALL_THRESHOLD": None,
            "CONTEXT_ATTACH_THRESHOLD": None}})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged(), {})

    def setUp(self) -> None:
        super().setUp()
        # 中间件 CSRF 收口后，/api 变更接口要求 Origin/Referer 至少其一；
        # 默认带同源 Origin 模拟浏览器 fetch 行为（与 test_server._client 对齐）
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def test_get_env_returns_schema_and_state(self) -> None:
        res = self.client.get("/api/settings/env")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["filePath"], str(self.staged_path))
        keys = [i["key"] for i in data["items"]]
        self.assertIn("LOG_LEVEL", keys)
        for item in data["items"]:
            self.assertIn(item["source"], ("default", "dotenv", "env", "override"))
            self.assertIn("current", item)
            self.assertIn("staged", item)
        self.assertEqual(len(data["secrets"]), 12)
        self.assertEqual(
            {s["name"] for s in data["secrets"]},
            {
                "AI_API_KEY",
                "AI_JUDGE_API_KEY",
                "AI_GEN_API_KEY",
                "EMBED_API_KEY",
                "WEFLOW_API_TOKEN",
                "WEFLOW_IMG_AES_KEY",
                "WEFLOW_IMG_XOR_KEY",
                "WEFLOW_DB_KEYS",
                "WEFLOW_LEGACY_API_TOKEN",
                "QQFLOW_API_TOKEN",
                "QQFLOW_KEY",
                # rag 插件密钥（RAG_ 前缀归插件域，与 WEFLOW_/QQFLOW_ 同级）
                "RAG_API_KEY",
            },
        )

    def _env_items(self) -> dict[str, dict]:
        """GET 一次并把 items 按 key 建索引（覆盖态断言共用）。"""
        data = self.client.get("/api/settings/env").json()
        return {item["key"]: item for item in data["items"]}

    def test_put_stages_and_get_reports_draft_state(self) -> None:
        # 暂存后 source 仍是**启动快照**（本进程还在用启动时的值），草稿与下次启动值
        # 由 staged/expected_* 表达；只有被更高层压住时才置 overridden。
        # 宿主环境若预置 LOG_LEVEL 会改变来源判定，测试内隔离该变量。
        with _env_without("LOG_LEVEL"):
            res = self.client.put(
                "/api/settings/env", json={"items": {"LOG_LEVEL": "DEBUG"}}
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(read_staged(), {"LOG_LEVEL": "DEBUG"})
            data = self.client.get("/api/settings/env").json()
            log_level = next(i for i in data["items"] if i["key"] == "LOG_LEVEL")
            self.assertEqual(log_level["staged"], "DEBUG")
            self.assertEqual(log_level["source"], "default")
            self.assertFalse(log_level["overridden"])
            self.assertEqual(log_level["expected_source"], "override")
            self.assertEqual(log_level["expected_value"], "DEBUG")

    def test_draft_blocked_by_project_dotenv_is_marked_overridden(self) -> None:
        """覆盖态属预期语义：草稿会不会在下次启动被更高层压住。"""
        write_staged({"LOG_LEVEL": "DEBUG"})
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
            with _env_without("LOG_LEVEL"), patch.object(
                paths, "project_dotenv_path", return_value=project
            ):
                items = self._env_items()
        item = items["LOG_LEVEL"]
        self.assertEqual(item["staged"], "DEBUG")
        self.assertTrue(item["overridden"])
        self.assertEqual(item["override_source"], "dotenv")
        self.assertEqual(item["override_value"], "INFO")
        self.assertEqual(item["expected_source"], "dotenv")
        self.assertEqual(item["expected_value"], "INFO")

    def test_draft_applies_next_start_when_nothing_overrides(self) -> None:
        write_staged({"LOG_LEVEL": "DEBUG"})
        with _env_without("LOG_LEVEL"):
            item = self._env_items()["LOG_LEVEL"]
        self.assertFalse(item["overridden"])
        self.assertIsNone(item["override_source"])
        self.assertEqual(item["expected_source"], "override")
        self.assertEqual(item["expected_value"], "DEBUG")

    def test_invalid_expected_config_marks_unavailable_without_500(self) -> None:
        """运行中把配置改坏：设置页不得 500，expected_* 标不可用并给脱敏摘要。"""
        write_staged({"SERVER_PORT": "not-a-number"})
        with _env_without("SERVER_PORT"):
            items = self._env_items()
        item = items["SERVER_PORT"]
        self.assertFalse(item["expectedAvailable"])
        self.assertNotIn("not-a-number", item["expectedError"], "摘要不得回显原始值")
        self.assertIsNone(item["expected_value"])
        self.assertIn("LOG_LEVEL", items, "其余字段仍须可展示")

    def test_put_multi_json_array(self) -> None:
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"PLUGINS": json.dumps(["weflow", "qqflow"])}},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged()["PLUGINS"], '["weflow","qqflow"]')

    def test_put_rejects_required_plugin_not_enabled(self) -> None:
        """必选但未启用：暂存时就要拦下，不能等到下次启动才中止。

        两个键由面板分别写入，单独看都合法、合起来矛盾；一旦落盘，用户只能在
        启动失败后回头比对两份名单。
        """
        res = self.client.put(
            "/api/settings/env",
            json={
                "items": {
                    "PLUGINS": json.dumps(["weflow"]),
                    "PLUGINS_REQUIRED": json.dumps(["benchmark"]),
                }
            },
        )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(
            any(
                i["type"] == "required_not_enabled" and i["plugin"] == "benchmark"
                for i in issues
            ),
            issues,
        )
        # 拒绝时不落盘：暂存态保持调用前原样
        self.assertNotIn("PLUGINS_REQUIRED", read_staged())

    def test_put_rejects_dropping_a_required_plugin(self) -> None:
        """已暂存的必选插件，不能被后续写入挤出启用列表。"""
        ok = self.client.put(
            "/api/settings/env",
            json={
                "items": {
                    "PLUGINS": json.dumps(["weflow", "benchmark"]),
                    "PLUGINS_REQUIRED": json.dumps(["benchmark"]),
                }
            },
        )
        self.assertEqual(ok.status_code, 200)
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"PLUGINS": json.dumps(["weflow"])}},
        )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(
            any(
                i["type"] == "required_not_enabled" and i["plugin"] == "benchmark"
                for i in issues
            ),
            issues,
        )
        # 写入被拒：先前的暂存态原样保留（必选仍在，插件仍在启用列表）
        staged = read_staged()
        self.assertEqual(staged["PLUGINS_REQUIRED"], json.dumps(["benchmark"]))
        self.assertIn("benchmark", json.loads(staged["PLUGINS"]))

    def test_put_rejects_unknown_required_plugin(self) -> None:
        """必选名单里的未知名同样要在暂存期拦下（启动期只会说「未发现」）。

        没有管理器可校验时（测试进程常见）拿不到插件清单，类型会落到
        「必选但未启用」那一类——关键是**拒绝并点名**，而不是放行到启动期才炸。
        """
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"PLUGINS_REQUIRED": json.dumps(["no-such-plugin"])}},
        )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(
            any(i["plugin"] == "no-such-plugin" for i in issues),
            issues,
        )

    def test_put_accepts_required_plugin_when_enabled(self) -> None:
        """自洽的组合照常放行：必选插件同时在启用列表里。"""
        res = self.client.put(
            "/api/settings/env",
            json={
                "items": {
                    "PLUGINS": json.dumps(["weflow", "benchmark"]),
                    "PLUGINS_REQUIRED": json.dumps(["benchmark"]),
                }
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged()["PLUGINS_REQUIRED"], json.dumps(["benchmark"]))

    def test_dynamic_plugin_schema_is_rendered_validated_and_saved(self) -> None:
        dynamic = [
            {
                "key": "RAG_TOP_K",
                "type": "number",
                "numberKind": "integer",
                "min": 1,
                "label": "向量召回条数",
                "plugin": "rag",
                "pluginStatus": "loaded",
                "current": 12,
                "secret": False,
            },
            {
                "key": "RAG_API_KEY",
                "type": "text",
                "label": "RAG API Key",
                "plugin": "rag",
                "pluginStatus": "loaded",
                "secret": True,
            },
        ]
        with patch.object(settings_routes, "get_settings_schema", return_value=dynamic):
            data = self.client.get("/api/settings/env").json()
            item = next(i for i in data["items"] if i["key"] == "RAG_TOP_K")
            self.assertEqual(item["plugin"], "rag")
            self.assertEqual(item["current"], 12)
            self.assertIn(
                {
                    "name": "RAG_API_KEY",
                    "label": "RAG API Key",
                    "plugin": "rag",
                    "configured": False,
                    "keyringConfigured": False,
                },
                data["secrets"],
            )
            res = self.client.put(
                "/api/settings/env", json={"items": {"RAG_TOP_K": "20"}}
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(read_staged()["RAG_TOP_K"], "20")
            self.assertEqual(
                self.client.put(
                    "/api/settings/env", json={"items": {"RAG_TOP_K": "0"}}
                ).status_code,
                422,
            )
            self.assertEqual(
                self.client.post(
                    "/api/settings/secrets",
                    json={"name": "RAG_API_KEY", "value": "fake-rag-key"},
                ).status_code,
                200,
            )

    def test_empty_manager_schema_hides_plugin_secrets(self) -> None:
        with patch.object(settings_routes, "get_settings_schema", return_value=[]), patch.object(
            settings_routes, "has_settings_schema_callback", return_value=True
        ):
            data = self.client.get("/api/settings/env").json()
        self.assertEqual(
            {secret["name"] for secret in data["secrets"]},
            {"AI_API_KEY", "EMBED_API_KEY", "AI_JUDGE_API_KEY", "AI_GEN_API_KEY"},
        )

    def test_core_schema_is_derived_from_settings_fields(self) -> None:
        keys = {
            item["key"] for item in self.client.get("/api/settings/env").json()["items"]
        }
        expected = {
            str(field.alias)
            for field in Settings.model_fields.values()
            if field.alias and field.annotation is not SecretStr
        }
        self.assertTrue(expected <= keys)

    def test_schema_carries_apply_when_per_field(self) -> None:
        """GET 随 schema 下发采用时点：插件声明项按声明、核心项回落 restart。
        回调只在 main 启动序列注入，测试里以 benchmark 的真实 schema 作桩——
        合并层（{**meta, **_item_state}）必须原样透传 applyWhen，丢字段会让
        前端把运行参数误标成「重启生效」。"""
        from briefdesk.plugins.benchmark.plugin import BenchmarkPlugin

        items = {
            item["key"]: item
            for item in self.client.get("/api/settings/env").json()["items"]
        }
        self.assertEqual(items["LOG_LEVEL"]["applyWhen"], "restart")
        with patch.object(
            settings_routes,
            "get_settings_schema",
            return_value=BenchmarkPlugin().settings_schema(),
        ):
            items = {
                item["key"]: item
                for item in self.client.get("/api/settings/env").json()["items"]
            }
        self.assertEqual(items["BENCHMARK_PAUSE_PIPELINE"]["applyWhen"], "next_run")
        self.assertEqual(items["BENCHMARK_KEEP_RUNS"]["applyWhen"], "next_cleanup")

    def test_ai_reasoning_effort_is_select_with_all_values(self) -> None:
        """推理强度必须渲染成下拉：options 按环境键名登记，否则只是文本框。"""
        from briefdesk.config import REASONING_EFFORT_VALUES

        res = self.client.get("/api/settings/env")
        item = next(
            i for i in res.json()["items"] if i["key"] == "AI_REASONING_EFFORT"
        )
        self.assertEqual(item["type"], "select")
        self.assertEqual(item["options"], list(REASONING_EFFORT_VALUES))

    def test_ai_reasoning_effort_rejects_unknown_value(self) -> None:
        res = self.client.put(
            "/api/settings/env", json={"items": {"AI_REASONING_EFFORT": "bogus"}}
        )
        self.assertEqual(res.status_code, 422)

    def test_ai_pseudonymize_names_rejects_unknown_value(self) -> None:
        """非法枚举必须在暂存阶段就被拒：放行等于「保存成功、重启失败」。

        该项是下拉（options 已在 _core_schema 登记），未登记 options 时它会渲染成
        文本框且 PUT 放行任意字符串，非法值要等到下次启动才由 validator 拦下。
        """
        res = self.client.put(
            "/api/settings/env", json={"items": {"AI_PSEUDONYMIZE_NAMES": "maybe"}}
        )
        self.assertEqual(res.status_code, 422)
        self.assertEqual(read_staged(), {})

    def test_ai_pseudonymize_names_blank_stages_and_means_auto(self) -> None:
        """清空输入存成空串，下次启动解析为 auto（不是非法值、不是删除键）。

        空串与「恢复默认」（PUT null 删键）是两件事：前者是用户显式选择「按自动
        判断」并留下草稿，后者是把该项交还给默认层。两者最终语义相同，但暂存态
        与来源展示不同，前端行级贴片依赖这个差别。
        """
        with _env_without("AI_PSEUDONYMIZE_NAMES"):
            res = self.client.put(
                "/api/settings/env",
                json={"items": {"AI_PSEUDONYMIZE_NAMES": ""}},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(read_staged(), {"AI_PSEUDONYMIZE_NAMES": ""})
            item = res.json()["items"]["AI_PSEUDONYMIZE_NAMES"]
            self.assertEqual(item["staged"], "")
            # 下次启动值走真实解析链：空串 → auto
            self.assertEqual(item["expected_value"], "auto")
            self.assertEqual(item["expected_source"], SOURCE_OVERRIDE)

    def test_put_rejects_unknown_key(self) -> None:
        res = self.client.put(
            "/api/settings/env", json={"items": {"NOT_A_REAL_KEY": "x"}}
        )
        self.assertEqual(res.status_code, 422)

    def test_put_rejects_invalid_number(self) -> None:
        res = self.client.put(
            "/api/settings/env", json={"items": {"SERVER_PORT": "99999"}}
        )
        self.assertEqual(res.status_code, 422)
        res = self.client.put(
            "/api/settings/env", json={"items": {"SERVER_PORT": "abc"}}
        )
        self.assertEqual(res.status_code, 422)
        self.assertEqual(read_staged(), {})

    def test_put_rejects_invalid_boolean_and_select(self) -> None:
        res = self.client.put(
            "/api/settings/env", json={"items": {"IGNORE_SELF": "maybe"}}
        )
        self.assertEqual(res.status_code, 422)
        res = self.client.put(
            "/api/settings/env", json={"items": {"LOG_LEVEL": "VERBOSE"}}
        )
        self.assertEqual(res.status_code, 422)

    def test_put_rejects_non_string_value(self) -> None:
        res = self.client.put("/api/settings/env", json={"items": {"LOG_LEVEL": 3}})
        self.assertEqual(res.status_code, 422)

    def test_put_null_restores_default(self) -> None:
        self.client.put("/api/settings/env", json={"items": {"LOG_LEVEL": "DEBUG"}})
        res = self.client.put(
            "/api/settings/env", json={"items": {"LOG_LEVEL": None}}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged(), {})

    def test_put_response_carries_fresh_item_state(self) -> None:
        # 行级贴片依据：响应携带受影响键的最终 staged/source（与 GET 同口径）；
        # source 依赖服务端解析链，客户端无法自行推算
        with _env_without("LOG_LEVEL"):
            res = self.client.put(
                "/api/settings/env", json={"items": {"LOG_LEVEL": "DEBUG"}}
            )
            self.assertEqual(res.status_code, 200)
            fresh = res.json()["items"]["LOG_LEVEL"]
            self.assertEqual(fresh["staged"], "DEBUG")
            self.assertEqual(fresh["source"], "default")  # 启动快照（本进程仍用默认值）
            self.assertFalse(fresh["overridden"])
            self.assertEqual(fresh["expected_source"], "override")
            self.assertEqual(fresh["expected_value"], "DEBUG")
            # 恢复默认：staged 回 None、source 脱离 override
            # （本地有 .env 时为 dotenv，CI 无 .env 时为 default，均合法）
            res = self.client.put(
                "/api/settings/env", json={"items": {"LOG_LEVEL": None}}
            )
            self.assertEqual(res.status_code, 200)
            item = res.json()["items"]["LOG_LEVEL"]
            self.assertIsNone(item["staged"])
            self.assertIn(item["source"], ("default", "dotenv"))

    def test_secret_set_get_delete(self) -> None:
        # 活链路冒烟：写入→GET/回传两枚为真、删除→两枚为假，全程无需再 patch
        # 核心 schema 常量（configured 已改按当前解析链现读，import 期快照不再
        # 参与判定）。conftest 的 autouse 夹具保证 env/项目 .env 层干净。
        res = self.client.post(
            "/api/settings/secrets",
            json={"name": "AI_API_KEY", "value": _VALID_SECRET},
        )
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.json()["configured"], True)
        self.assertIs(res.json()["keyringConfigured"], True)
        data = self.client.get("/api/settings/env").json()
        ai = next(s for s in data["secrets"] if s["name"] == "AI_API_KEY")
        self.assertTrue(ai["configured"])
        self.assertTrue(ai["keyringConfigured"])
        # 明文永不回传
        self.assertNotIn(_VALID_SECRET, json.dumps(data))
        res = self.client.delete("/api/settings/secrets/AI_API_KEY")
        self.assertEqual(res.status_code, 200)
        # 删除即未配置：钥匙串空了、也没有任何低层补位（夹具隔离了 env/.env）
        self.assertIs(res.json()["keyringConfigured"], False)
        self.assertIs(res.json()["configured"], False)
        ai = next(
            s
            for s in self.client.get("/api/settings/env").json()["secrets"]
            if s["name"] == "AI_API_KEY"
        )
        self.assertFalse(ai["configured"])
        self.assertFalse(ai["keyringConfigured"])
        # 幂等删除
        self.assertEqual(
            self.client.delete("/api/settings/secrets/AI_API_KEY").status_code,
            200,
        )

    def test_secret_separates_effective_and_keyring_configuration(self) -> None:
        # 两枚状态独立：env 层有值而钥匙串无条目 → configured=True、
        # keyringConfigured=False。旧实现靠 patch import 期常量伪造 configured
        # （正是缺陷温床）；现在按真实注入断言，import 期快照里根本没有该值。
        with patch.dict(os.environ, {"AI_API_KEY": _VALID_SECRET}):
            data = self.client.get("/api/settings/env").json()
        ai = next(s for s in data["secrets"] if s["name"] == "AI_API_KEY")
        self.assertTrue(ai["configured"])
        self.assertFalse(ai["keyringConfigured"])
        self.assertNotIn(_VALID_SECRET, json.dumps(data), "configured 只出布尔，不回显值")

    def test_keyring_empty_string_not_configured(self) -> None:
        # keyring 空串条目不得判「已配置」——`secrets set X ""`
        # 会在钥匙串留下空串，is not None 会误报已配置，与实际解析链相反。
        # 直接给 fake backend 灌空串（比 patch get_secret 更真实地走读取路径）。
        keyring.set_password("briefdesk", "AI_API_KEY", "")
        data = self.client.get("/api/settings/env").json()
        ai = next(s for s in data["secrets"] if s["name"] == "AI_API_KEY")
        self.assertFalse(ai["configured"])
        self.assertFalse(ai["keyringConfigured"], "空串条目应判未配置")

    def test_secret_rejects_unknown_name_and_empty_value(self) -> None:
        res = self.client.post(
            "/api/settings/secrets", json={"name": "OTHER", "value": "x"}
        )
        self.assertEqual(res.status_code, 422)
        res = self.client.post(
            "/api/settings/secrets", json={"name": "AI_API_KEY", "value": ""}
        )
        self.assertEqual(res.status_code, 422)
        self.assertEqual(
            self.client.delete("/api/settings/secrets/OTHER").status_code, 422
        )


class SecretConfiguredLiveTest(StagedFileTestCase):
    """configured 徽章的活判定契约：按当前解析链现读，import 期快照不得生效。

    失败模式（本组用例逐条对应）：旧实现的 configured 冻结在 import 期——
    运行中删掉钥匙串条目/环境变量后，徽章持续谎报「已配置」直到重启，用户按
    谎报的来源排查却找不到东西。判定只认**胜出值的真值**，不认层存在性：
    环境变量留了空串行时真实解析链采纳 ''（未配置），按「层存在」判会谎报。
    （独立基座 + 自建 client——继承 EnvRoutesTest 会把父类用例重复收集。）
    """

    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def _ai_state(self) -> tuple[bool, bool]:
        s = next(
            x
            for x in self.client.get("/api/settings/env").json()["secrets"]
            if x["name"] == "AI_API_KEY"
        )
        return s["configured"], s["keyringConfigured"]

    def test_stale_import_snapshot_never_wins(self) -> None:
        """杀「configured 读 import 期 meta」回归的稳定形态。

        patch 常量提供的是**陈旧 True**（编码用户症状的成因：import 期当时确有
        配置），同时各实时层全空——断言活状态胜出（False）。旧消费逻辑在此必红
        （它信 meta），干净 CI 上同样成立，不依赖宿主环境。
        """
        stale = [
            {**item, "configured": True}
            for item in settings_routes._CORE_SECRET_SCHEMA
        ]
        with patch.object(settings_routes, "_CORE_SECRET_SCHEMA", stale):
            configured, keyring_configured = self._ai_state()
        self.assertFalse(
            configured,
            "import 期冻结值不得压过实时判定（夹具已隔离 keyring/env/.env 各层）",
        )
        self.assertFalse(keyring_configured)

    def test_env_empty_string_is_not_configured(self) -> None:
        """空串压制形态：环境变量 `AI_API_KEY=` 时真实链采纳 ''（未配置）。

        按「层存在」判（source != default / 层列表非空）在此会谎报 True——
        这是活判定实现的红线；与 KeyringSource 的真值过滤同口径。
        """
        with patch.dict(os.environ, {"AI_API_KEY": ""}):
            configured, _ = self._ai_state()
        self.assertFalse(configured, "空串胜出值应按未配置，不得按层存在谎报")

    def test_project_dotenv_layer_counts_as_configured(self) -> None:
        """项目 .env 层的密钥值也是「已配置（环境变量/.env）」，钥匙串不沾光。"""
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text(f"AI_API_KEY={_VALID_SECRET}\n", encoding="utf-8")
            with (
                patch.object(paths, "project_dotenv_path", return_value=project),
                _env_without("AI_API_KEY"),
            ):
                configured, keyring_configured = self._ai_state()
                body = self.client.get("/api/settings/env").text
        self.assertTrue(configured)
        self.assertFalse(keyring_configured, "dotenv 配置不得报成钥匙串配置")
        self.assertNotIn(_VALID_SECRET, body, "判定读盘只出布尔，响应不得回显值")

    def test_db_keys_unparseable_segments_are_not_configured(self) -> None:
        """DB_KEYS 判定必须走 get_db_keys()（分段合并＋JSON 校验）而非 get_secret()。

        失败模式：往规范名塞一段非 JSON（模拟坏数据/截断），get_secret 视角
        「有条目」，解析链视角值不可用（''）——判定若用 get_secret 会在 POST 回传
        谎报已配置，而紧接着的 GET 说未配置，同一资源两个答案。
        """
        keyring.set_password("briefdesk", "WEFLOW_DB_KEYS", "not-json")
        # 宿主 shell 若导出过 WEFLOW_DB_KEYS，低层会补位成有效值让本用例只在
        # 开发机红（conftest 只清核心 Settings 的键，DB_KEYS 属插件域）——
        # 判据必须只看 keyring 段本身，显式排除环境变量层。
        with _env_without("WEFLOW_DB_KEYS"):
            data = self.client.get("/api/settings/env").json()
        db = next(s for s in data["secrets"] if s["name"] == "WEFLOW_DB_KEYS")
        self.assertFalse(db["configured"], "坏 JSON 的库密钥映射不是有效配置")
        self.assertFalse(
            db["keyringConfigured"],
            "keyringConfigured 同样必须走分段+解析校验（与 _read_value 同源）",
        )

    def test_keyring_field_names_parity_with_env_keys(self) -> None:
        """全部模型 KEYRING_FIELDS 值 == field_env_key 值（活判定的承重前提）。

        失败模式：`_secret_effective` 用 schema/env 键查 keyring，而真实链
        `KeyringSource._read_value` 用 `KEYRING_FIELDS` 的值查——两串分叉时徽章
        静默报未配置（查了个不存在的名），旧实现从实例取值不受此影响，是活判定
        **新引入**的耦合。今天 12 对全等；此用例把它变成响亮失败。
        """
        from pydantic_settings import BaseSettings

        from briefdesk.plugins.qqflow.config import QqFlowSettings
        from briefdesk.plugins.rag.config import RagSettings
        from briefdesk.plugins.weflow.config import WeFlowSettings
        from briefdesk.plugins.weflow_legacy.config import WeFlowLegacySettings

        models: list[type[BaseSettings]] = [
            Settings,
            WeFlowSettings,
            WeFlowLegacySettings,
            QqFlowSettings,
            RagSettings,
        ]
        pairs: set[tuple[str, str]] = set()
        for model in models:
            for field_name, secret_name in getattr(model, "KEYRING_FIELDS", {}).items():
                pairs.add((secret_name, field_env_key(model, field_name)))
        self.assertEqual(len(pairs), 12, f"密钥对数与现状不符：{len(pairs)} 对——新增密钥时同步核对")
        for secret_name, env_key in pairs:
            self.assertEqual(
                env_key,
                secret_name,
                f"{secret_name} 的 keyring 查找名与 env 键分叉，活判定会静默报未配置",
            )

    def test_core_secret_keys_match_keyring_fields(self) -> None:
        """静态元数据的键集合钉住 == Settings.KEYRING_FIELDS 值集。

        旧实现从 _core_schema() 过滤 secret 派生（SecretStr 注解口径）；静态化
        改为从 KEYRING_FIELDS 派生（解析链口径）——两条口径今天等价，将来某人
        只加 SecretStr 字段不登记 KEYRING_FIELDS（或反之）时分叉，白名单会静默
        漏键。此用例把等价性变成响亮失败。
        """
        self.assertEqual(
            {item["key"] for item in settings_routes._CORE_SECRET_SCHEMA},
            set(Settings.KEYRING_FIELDS.values()),
        )


class PluginToggleRoutesTest(StagedFileTestCase):
    """「插件」面板路由：GET plugins 数组（核心/可选 + 期望启用态）、
    PUT PLUGINS 的依赖/互斥复检（409）与 PLUGINS_DISABLED 键淘汰。"""

    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    _META: ClassVar[list[dict]] = [
        {
            "name": "weflow",
            "version": "1.0.0",
            "dependencies": [],
            "conflicts": ["weflow-legacy"],
            "core": False,
        },
        {
            "name": "ai_provider",
            "version": "1.0.0",
            "dependencies": [],
            "conflicts": [],
            "core": True,
        },
    ]

    def test_get_returns_plugin_toggle_data(self) -> None:
        infos = [
            {"name": "weflow", "version": "1.0.0", "status": "disabled",
             "reason": "未启用：在 PLUGINS 中列出或经「插件」面板开关即可启用",
             "has_frontend": False, "core": False},
            {"name": "ai_provider", "version": "1.0.0", "status": "loaded",
             "reason": "", "has_frontend": False, "core": True},
            # 加载失败记录（无插件实例、无元数据）应兜底展示
            {"name": "ghost", "version": "", "status": "failed",
             "reason": "entry point 加载失败", "has_frontend": False, "core": False},
        ]
        # 隔离宿主环境：config 单例回落值与 PLUGINS 来源判定均指向干净默认
        with patch.object(
            settings_routes, "get_plugin_meta", return_value=self._META
        ), patch.object(
            settings_routes, "get_plugins_info", return_value=infos
        ), patch.object(
            settings_routes, "config", Settings(
                plugins=[], plugins_required=[], plugin_path=""
            )
        ), patch.object(
            settings_routes, "_plugins_source", return_value="default"
        ):
            data = self.client.get("/api/settings/env").json()
        plugins = {p["name"]: p for p in data["plugins"]}
        self.assertIs(plugins["ai_provider"]["core"], True)
        self.assertIs(plugins["ai_provider"]["enabled"], True)  # 核心恒启用
        self.assertIs(plugins["weflow"]["enabled"], False)  # 默认 PLUGINS=[]，未列出即禁用
        self.assertEqual(plugins["weflow"]["status"], "disabled")
        self.assertIn("ghost", plugins)  # 失败记录兜底可见
        self.assertEqual(plugins["ghost"]["status"], "failed")
        self.assertEqual(data["pluginsSource"], "default")
        # PLUGINS 项带 hidden 标记（由插件面板编辑）；PLUGINS_DISABLED 已淘汰
        plugins_item = next(i for i in data["items"] if i["key"] == "PLUGINS")
        self.assertIs(plugins_item["hidden"], True)
        self.assertNotIn("PLUGINS_DISABLED", {i["key"] for i in data["items"]})
        # 芯片选项不含通配符
        self.assertNotIn("*", data["pluginOptions"])

    def test_get_enabled_follows_staged_value(self) -> None:
        # 排除宿主环境 PLUGINS（env > .env > 暂存 > 默认）：来源判定若被宿主
        # PLUGINS 抢占，pluginsSource 会返回 'env' 而非本用例期望的 'default'
        # （本进程没有被更高层压住，开关重启后生效）
        with _env_without("PLUGINS"):
            write_staged({"PLUGINS": '["weflow"]'})
            with patch.object(
                settings_routes, "get_plugin_meta", return_value=self._META
            ), patch.object(settings_routes, "get_plugins_info", return_value=[]):
                data = self.client.get("/api/settings/env").json()
        self.assertEqual(
            {p["name"]: p["enabled"] for p in data["plugins"]},
            {"weflow": True, "ai_provider": True},
        )
        # 实时来源语义：暂存层提供 PLUGINS 时 pluginsSource=override（开关仍可编辑，
        # 只有 env/.env 压住才 overridden）——旧断言按启动快照写 default，按新语义改写
        self.assertEqual(data["pluginsSource"], "override")
        self.assertFalse(data["pluginsOverridden"])

    def test_put_plugins_conflict_rejected_409(self) -> None:
        issues = [
            {
                "type": "conflict",
                "plugin": "weflow",
                "detail": "与 weflow-legacy 互斥，两者不可同时启用",
            }
        ]
        with patch.object(
            settings_routes, "validate_plugin_selection", return_value=issues
        ):
            res = self.client.put(
                "/api/settings/env",
                json={"items": {"PLUGINS": json.dumps(["weflow", "weflow-legacy"])}},
            )
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["detail"]["issues"], issues)
        self.assertNotIn("PLUGINS", read_staged())  # 校验失败不落盘

    def test_put_plugins_valid_selection_stages(self) -> None:
        with patch.object(
            settings_routes, "validate_plugin_selection", return_value=[]
        ):
            res = self.client.put(
                "/api/settings/env",
                json={"items": {"PLUGINS": json.dumps(["weflow"])}},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged()["PLUGINS"], '["weflow"]')

    def test_put_plugins_disabled_key_rejected(self) -> None:
        # PLUGINS_DISABLED 已随通配语义一并移除：键不再在白名单
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"PLUGINS_DISABLED": json.dumps(["weflow-legacy"])}},
        )
        self.assertEqual(res.status_code, 422)
        self.assertEqual(read_staged(), {})


class DeletePluginsFallbackTest(StagedFileTestCase):
    """删除暂存名单不得回落启动 config.plugins，解析失败不等同无冲突。

    旧行为：删除最后一个 PLUGINS 暂存后 _desired_plugins 回落 config.plugins，
    「暂存含 benchmark + REQUIRED 含 benchmark」的组合在运行中删除 PLUGINS 会
    被放行——保存成功、重启必失败（required_not_enabled）。
    """

    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def test_delete_only_staged_plugins_conflicts_with_required(self) -> None:
        """暂存 PLUGINS+REQUIRED 后删除 PLUGINS：预期启用名单 []，409 拒绝且文件不变。"""
        ok = self.client.put(
            "/api/settings/env",
            json={
                "items": {
                    "PLUGINS": json.dumps(["benchmark"]),
                    "PLUGINS_REQUIRED": json.dumps(["benchmark"]),
                }
            },
        )
        self.assertEqual(ok.status_code, 200)
        before = read_staged()
        res = self.client.put(
            "/api/settings/env", json={"items": {"PLUGINS": None}}
        )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(
            any(
                i["type"] == "required_not_enabled" and i["plugin"] == "benchmark"
                for i in issues
            ),
            issues,
        )
        self.assertEqual(read_staged(), before, "拒绝时暂存必须原样保留")

    def test_delete_last_plugins_without_required_resets_to_default(self) -> None:
        """无必选约束时删除 PLUGINS：合法，预期名单为默认空——不是启动旧值。"""
        ok = self.client.put(
            "/api/settings/env", json={"items": {"PLUGINS": json.dumps(["benchmark"])}}
        )
        self.assertEqual(ok.status_code, 200)
        res = self.client.put(
            "/api/settings/env", json={"items": {"PLUGINS": None}}
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("PLUGINS", read_staged())

    def test_clear_both_plugin_keys_at_once(self) -> None:
        """同请求清两键：按剩余层校验，合法时成功（恢复出厂默认）。"""
        ok = self.client.put(
            "/api/settings/env",
            json={
                "items": {
                    "PLUGINS": json.dumps(["benchmark"]),
                    "PLUGINS_REQUIRED": json.dumps(["benchmark"]),
                }
            },
        )
        self.assertEqual(ok.status_code, 200)
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"PLUGINS": None, "PLUGINS_REQUIRED": None}},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged(), {})

    def test_broken_staged_plugins_required_reports_unavailable(self) -> None:
        """暂存 REQUIRED 是坏 JSON（经直写绕过 normalize）：PUT 任何插件键都 409 点名，不放行。"""
        write_staged({"PLUGINS_REQUIRED": "[17]"})
        res = self.client.put(
            "/api/settings/env", json={"items": {"PLUGINS": json.dumps(["benchmark"])}}
        )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(any(i["type"] == "unavailable" for i in issues), issues)
        # 不落盘
        self.assertEqual(read_staged()["PLUGINS_REQUIRED"], "[17]")
        self.assertNotIn("PLUGINS", read_staged())


class PluginsExpectedUnavailableTest(StagedFileTestCase):
    """名单不可用时 GET 显式说明、enabled 显式未知；预检与回读同源（含变量展开）。"""

    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def test_get_reports_expected_error_and_unknown_enabled(self) -> None:
        """暂存 PLUGINS 坏 JSON：GET 不 500，pluginsExpectedError 非空，enabled 显式未知。"""
        write_staged({"PLUGINS": "not-json"})
        with patch.object(settings_routes, "get_plugin_meta", return_value=[]):
            data = self.client.get("/api/settings/env").json()
        self.assertIn("PLUGINS 不是合法 JSON", data["pluginsExpectedError"])
        self.assertTrue(
            all(p["enabled"] is None for p in data["plugins"]),
            data["plugins"],
        )

    def test_project_env_plugins_surface_in_expected_error(self) -> None:
        """高层 .env 提供坏名单：同样显式不可用（预检按共享层序，不只看暂存）。"""
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text("PLUGINS=not-json\n", encoding="utf-8")
            with _env_without("PLUGINS"), patch.object(
                paths, "project_dotenv_path", return_value=project
            ), patch.object(settings_routes, "get_plugin_meta", return_value=[]):
                data = self.client.get("/api/settings/env").json()
        self.assertIn("PLUGINS 不是合法 JSON", data["pluginsExpectedError"])

    def test_staged_value_with_variable_expr_is_rejected_422(self) -> None:
        """暂存层是字面量层：值含 ${VAR} 在规范化层直接拒绝。

        此前暂存按 dotenv 默认插值解析：读到的会是环境变量展开值而非用户
        原文，随后的写入路径把展开值重新序列化落成明文——环境里的秘密经
        「无关字段的保存」持久化。字面量化后此类表达式没有合法形态。
        """
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"AI_MODEL": "${BD_TEST_SECRET_VAR}"}},
        )
        self.assertEqual(res.status_code, 422)
        self.assertIn("${VAR}", res.json()["detail"])
        self.assertNotIn("AI_MODEL", read_staged())

    def test_put_with_broken_higher_layer_plugins_and_valid_required_is_409(self) -> None:
        """高层坏 PLUGINS + 有效必选名单时 PUT 必须 409，不能把异常冒成 500。

        必选复检内部要读启用名单；那条路径若不受保护，坏名单会以未捕获异常的形式
        穿出路由（生产即 500，用户只看到「服务器错误」，也没有可据此修复的 issue 明细）。
        """
        write_staged({"PLUGINS_REQUIRED": json.dumps(["benchmark"])})
        with patch.dict(os.environ, {"PLUGINS": "not-json"}):
            res = self.client.put(
                "/api/settings/env",
                json={"items": {"PLUGINS_REQUIRED": json.dumps(["benchmark"])}},
            )
        self.assertEqual(res.status_code, 409)
        issues = res.json()["detail"]["issues"]
        self.assertTrue(
            any(i["type"] == "unavailable" and i.get("key") == "PLUGINS" for i in issues),
            issues,
        )
        # 拒绝时不落盘：暂存保持调用前原样
        self.assertEqual(read_staged(), {"PLUGINS_REQUIRED": json.dumps(["benchmark"])})

    def test_put_rejects_write_when_staged_unreadable(self) -> None:
        """暂存读不出来时拒绝写入（409），不把读失败当「无暂存」覆盖成空文件。"""
        write_staged({"LOG_LEVEL": "DEBUG"})
        before = self.staged_path.read_bytes()
        with patch.object(
            settings_routes, "prepare_staged_write", side_effect=StagedReadError("boom")
        ):
            res = self.client.put(
                "/api/settings/env", json={"items": {"LOG_LEVEL": "INFO"}}
            )
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.staged_path.read_bytes(), before)


class FrontendGuardTest(unittest.TestCase):
    """前端面板与端点引用守卫（防漂移）。"""

    def test_index_html_has_env_panel(self) -> None:
        html = (_REPO_ROOT / "briefdesk" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-panel="env"', html)
        self.assertIn('id="env-items"', html)
        self.assertIn('id="env-secrets"', html)
        self.assertIn('id="env-file-path"', html)

    def test_index_html_has_plugins_toggle_panel(self) -> None:
        html = (_REPO_ROOT / "briefdesk" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-panel="plugins"', html)
        self.assertIn('id="plugins-list"', html)
        # 恢复出口按钮：坏值落在本机暂存层时的原子清除入口（双 null 一次请求）
        self.assertIn('id="plugins-clear-staged"', html)
        self.assertIn("data-plugins-clear", html)

    def test_app_js_references_env_endpoints(self) -> None:
        js = (_REPO_ROOT / "briefdesk" / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"/api/settings/env"', js)
        self.assertIn('"/api/settings/secrets"', js)
        self.assertIn("data-env-restore", js)
        self.assertIn("data-sec-set", js)
        self.assertIn("keyringConfigured", js)
        self.assertIn('class="env-input"', js)

    def test_app_js_references_plugin_toggle_flow(self) -> None:
        js = (_REPO_ROOT / "briefdesk" / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("data-plugin-toggle", js)
        self.assertIn("_onPluginToggle", js)
        self.assertIn("renderPluginToggles", js)
        self.assertIn("_pluginChanges", js)
        # 恢复出口：按钮显隐跟随 pluginsExpectedError；请求体是原子双 null
        self.assertIn("plugins-clear-staged", js)
        self.assertIn("data-plugins-clear", js)
        self.assertIn("PLUGINS_REQUIRED: null", js)
        # 多选控件不再注入通配符选项
        self.assertNotIn('opts.unshift("*")', js)


#: `.env.example` 允许保持主动赋值的键：密钥 + 消息源必填项（新增须在此显式登记）
_TEMPLATE_ALLOWED_ACTIVE = {
    "AI_API_KEY",
    "EMBED_API_KEY",
    "RAG_API_KEY",
    "WEFLOW_LEGACY_API_TOKEN",
    "QQFLOW_API_TOKEN",
    "QQFLOW_KEY",
    "WEFLOW_WXID",
    "QQFLOW_QQ",
}


class EnvExampleTemplateTest(unittest.TestCase):
    """模板守卫：`.env.example` 的主动赋值键只允许显式登记的例外。

    为什么：显式赋值的键高于 UI 暂存值，而 `cp .env.example .env` 是文档教的第一步——
    钉死 UI 可编辑键会让「保存了却不生效」变成默认体验（纯假覆盖）。
    """

    def _template(self) -> str:
        return (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    def test_active_keys_are_registered_exceptions(self) -> None:
        actives = {
            match.group(1)
            for line in self._template().splitlines()
            if (match := re.match(r"^([A-Z][A-Z0-9_]*)=", line))
        }
        self.assertEqual(
            actives - _TEMPLATE_ALLOWED_ACTIVE,
            set(),
            "主动赋值键超出登记例外：会盖住 UI 暂存值（改成注释行或在例外清单登记）",
        )
        self.assertTrue(actives, "模板仍应保留密钥/消息源必填项作为主动赋值")

    def test_header_describes_new_priority(self) -> None:
        header = "\n".join(self._template().splitlines()[:24])
        self.assertIn("项目 .env > UI 暂存文件", header)
        self.assertIn("空串", header, "KEY= 空值会覆盖默认值，头部必须写明")

    def test_no_legacy_database_usage_guidance(self) -> None:
        text = self._template()
        self.assertNotIn("手动移动", text, "不得给旧库操作指引")
        self.assertNotIn("DB_PATH=C:", text, "不得出现旧库路径示例")
        self.assertIn("旧库不会被自动发现", text, "只保留边界说明")


if __name__ == "__main__":
    unittest.main()


class SourceLayerTest(StagedFileTestCase):
    """来源判定的边界：大小写、空串、显式层序（回归：小写键曾被漏看）。"""

    def test_lowercase_key_is_reported_as_dotenv(self) -> None:
        # 已复现的漂移：解析按 case_sensitive=False 采纳小写键，判定却精确匹配大写，
        # 结果「显示的来源」与「实际生效值」互相矛盾。
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text("db_path=lower-value\n", encoding="utf-8")
            with patch.object(paths, "project_dotenv_path", return_value=project):
                self.assertEqual(source_of("DB_PATH"), "dotenv")

    def test_empty_value_counts_as_provided(self) -> None:
        # `KEY=` 会以空串覆盖默认值（普通 str 字段得到 ''），因此算「已提供」
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text("LOG_LEVEL=\n", encoding="utf-8")
            with patch.object(paths, "project_dotenv_path", return_value=project):
                self.assertEqual(source_of("LOG_LEVEL"), "dotenv")

    def test_explicit_layers_replace_default_order(self) -> None:
        # 显式 `_env_file` 构造时，展示侧也要按那份文件判定（不再看默认两层）
        with tempfile.TemporaryDirectory() as d:
            explicit = Path(d) / "explicit.env"
            explicit.write_text("SERVER_PORT=3111\n", encoding="utf-8")
            self.assertEqual(
                source_of("SERVER_PORT", [(SOURCE_DOTENV, explicit)]), "dotenv"
            )
            self.assertEqual(source_of("SERVER_PORT"), "default")

    def test_env_lookup_is_case_insensitive(self) -> None:
        with _env_without("SERVER_PORT"), patch.dict(os.environ, {"server_port": "3222"}):
            self.assertEqual(source_of("SERVER_PORT"), "env")

    def test_lookup_value_skips_none_homonym(self) -> None:
        """同义键（仅大小写不同）中前者为 None 时取后者的值。

        None 表示该键没有值（dotenv 的无值行解析结果就是 None）；命中即返回会把
        另一个变体的有值行挡住。这是增强：只有同义键并存且其中一个是无值行的罕见
        形态会改变取值。
        """
        self.assertEqual(
            settings_env._lookup_value({"plugins": None, "PLUGINS": '["alpha"]'}, "PLUGINS"),
            '["alpha"]',
        )
        self.assertEqual(
            settings_env._lookup_value({"plugins": '["beta"]', "PLUGINS": None}, "PLUGINS"),
            '["beta"]',
        )


class FieldEnvKeyTest(unittest.TestCase):
    """字段 → 环境变量键：alias 优先，否则 env_prefix + 字段名大写。"""

    def test_alias_wins(self) -> None:
        self.assertEqual(field_env_key(Settings, "db_path"), "DB_PATH")

    def test_plugin_prefix_applied(self) -> None:
        from briefdesk.plugins.benchmark.config import BenchmarkSettings

        self.assertEqual(
            field_env_key(BenchmarkSettings, "keep_runs"), "BENCHMARK_KEEP_RUNS"
        )


class TwoLayerPriorityTest(StagedFileTestCase):
    """两个独立 dotenv 来源：项目 .env 高于暂存；wheel 模式只剩暂存。"""

    def test_project_dotenv_beats_staged(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            project = Path(d) / ".env"
            project.write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
            write_staged({"LOG_LEVEL": "DEBUG"})
            with _env_without("LOG_LEVEL"), patch.object(
                paths, "project_dotenv_path", return_value=project
            ):
                self.assertEqual(Settings().log_level, "INFO")
                self.assertEqual(source_of("LOG_LEVEL"), "dotenv")

    def test_wheel_mode_reads_staged_only(self) -> None:
        write_staged({"LOG_LEVEL": "DEBUG"})
        with _env_without("LOG_LEVEL"), patch.object(
            paths, "project_dotenv_path", return_value=None
        ):
            self.assertEqual(Settings().log_level, "DEBUG")
            self.assertEqual(source_of("LOG_LEVEL"), "override")


class EnvFileContractTest(unittest.TestCase):
    """显式 `_env_file`（含显式 None）完全取代两层；环境变量仍在其之上。"""

    class _Probe(KeyringSettingsBase):
        value: str = Field(default="default", alias="PROBE_VALUE")

    def test_five_forms(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            project = root / ".env"
            project.write_text("PROBE_VALUE=project\n", encoding="utf-8")
            staged = root / "settings.env"
            staged.write_text("PROBE_VALUE=staged\n", encoding="utf-8")
            explicit = root / "explicit.env"
            explicit.write_text("PROBE_VALUE=explicit\n", encoding="utf-8")
            with (
                _env_without("PROBE_VALUE"),
                patch.dict(os.environ, {"BRIEFDESK_SETTINGS_FILE": str(staged)}),
                patch.object(paths, "project_dotenv_path", return_value=project),
            ):
                self.assertEqual(self._Probe().value, "project")
                self.assertEqual(self._Probe(_env_file=str(explicit)).value, "explicit")
                self.assertEqual(self._Probe(_env_file=explicit).value, "explicit")
                self.assertEqual(self._Probe(_env_file=[project, staged]).value, "staged")
                self.assertEqual(self._Probe(_env_file=None).value, "default")
                with patch.dict(os.environ, {"PROBE_VALUE": "env"}):
                    self.assertEqual(self._Probe().value, "env")
                    self.assertEqual(self._Probe(_env_file=str(explicit)).value, "env")


class LiteralStagedLayerParseTest(unittest.TestCase):
    """解析侧与展示/写入侧同口径：暂存层不展开 ${VAR}，项目 .env 层仍展开。

    只有解析侧也关掉插值，「设置页看到的值」才等于「下次启动真正生效的值」；
    只关展示侧的话，用户看到的原文与进程实际消费的展开值会静默分叉。
    """

    class _Probe(KeyringSettingsBase):
        value: str = Field(default="default", alias="PROBE_VALUE")

    def test_staged_layer_literal_and_project_layer_interpolated(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            project = root / ".env"
            project.write_text(
                "PROBE_REF=project-ref\n", encoding="utf-8"
            )
            staged = root / "settings.env"
            staged.write_text(
                "PROBE_VALUE=${PROBE_REF}\nPROBE_REF=staged-ref\n", encoding="utf-8"
            )
            with (
                _env_without("PROBE_VALUE"),
                _env_without("PROBE_REF"),
                patch.dict(os.environ, {"BRIEFDESK_SETTINGS_FILE": str(staged)}),
                patch.object(paths, "project_dotenv_path", return_value=project),
            ):
                # 暂存层胜出：值是字面 ${PROBE_REF}，不是任何展开结果
                self.assertEqual(self._Probe().value, "${PROBE_REF}")
                # 展示侧（read_staged）同口径
                self.assertEqual(
                    read_staged()["PROBE_VALUE"], "${PROBE_REF}"
                )

    def test_project_layer_template_still_expands(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            project = root / ".env"
            project.write_text(
                "PROBE_BASE=project-base\nPROBE_VALUE=${PROBE_BASE}-x\n",
                encoding="utf-8",
            )
            staged = root / "settings.env"
            staged.write_text("", encoding="utf-8")
            with (
                _env_without("PROBE_VALUE"),
                _env_without("PROBE_BASE"),
                patch.dict(os.environ, {"BRIEFDESK_SETTINGS_FILE": str(staged)}),
                patch.object(paths, "project_dotenv_path", return_value=project),
            ):
                self.assertEqual(self._Probe().value, "project-base-x")

    def test_staged_redirect_to_other_filename_stays_literal(self) -> None:
        """暂存层重定向到非 settings.env 文件名时仍按字面量取值。

        BRIEFDESK_SETTINGS_FILE 可把暂存层指到任意文件名（测试/便携场景）；
        插值判定必须依据层身份（SOURCE_OVERRIDE）而不是文件名，否则重定向
        形态下展示/来源判定会展开暂存值、与解析侧字面量口径分叉。
        """
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            project = root / ".env"
            project.write_text("PROBE_REF=project-ref\n", encoding="utf-8")
            staged = root / "portable.env"
            staged.write_text(
                "PROBE_VALUE=${PROBE_REF}\nPROBE_REF=staged-ref\n", encoding="utf-8"
            )
            with (
                _env_without("PROBE_VALUE"),
                _env_without("PROBE_REF"),
                patch.dict(os.environ, {"BRIEFDESK_SETTINGS_FILE": str(staged)}),
                patch.object(paths, "project_dotenv_path", return_value=project),
            ):
                # resolve_alias_layers（展示/来源判定路径）：暂存层字面量
                layers = resolve_alias_layers("PROBE_VALUE")
                self.assertEqual(
                    layers, [(SOURCE_OVERRIDE, "${PROBE_REF}")]
                )
                # 解析侧同口径：真实构造拿到字面值
                self.assertEqual(self._Probe().value, "${PROBE_REF}")


class AllSettingsTwoLayerTest(StagedFileTestCase):
    """六个 Settings 类同口径：项目 .env 高于暂存（env_prefix 各自生效）。"""

    def _cases(self):
        from briefdesk.plugins.benchmark.config import BenchmarkSettings
        from briefdesk.plugins.qqflow.config import QqFlowSettings
        from briefdesk.plugins.rag.config import RagSettings
        from briefdesk.plugins.weflow.config import WeFlowSettings
        from briefdesk.plugins.weflow_legacy.config import WeFlowLegacySettings

        return [
            (Settings, "LOG_LEVEL", "log_level", "WARNING"),
            (WeFlowSettings, "WEFLOW_API_BASE", "api_base", "http://proj:1"),
            (WeFlowLegacySettings, "WEFLOW_LEGACY_API_BASE", "api_base", "http://proj:2"),
            (QqFlowSettings, "QQFLOW_API_BASE", "api_base", "http://proj:3"),
            (RagSettings, "RAG_MODEL", "model", "model-proj"),
            (BenchmarkSettings, "BENCHMARK_RUN_STALL_SECONDS", "run_stall_seconds", "1234"),
        ]

    def test_project_dotenv_beats_staged_for_every_class(self) -> None:
        for model, key, attr, raw in self._cases():
            with self.subTest(model=model.__name__):
                self.assertEqual(field_env_key(model, attr), key)
                with tempfile.TemporaryDirectory() as d:
                    project = Path(d) / ".env"
                    project.write_text(f"{key}={raw}\n", encoding="utf-8")
                    # 暂存写一个必然不同的合法值：若优先级反了就会读到它
                    write_staged({key: "0" if raw.isdigit() else "http://staged"})
                    with (
                        _env_without(key),
                        patch.object(paths, "project_dotenv_path", return_value=project),
                    ):
                        parsed = getattr(model(), attr)
                        expected = int(raw) if raw.isdigit() else raw
                        self.assertEqual(parsed, expected, key)


class ShadowedEnvKeysTest(unittest.TestCase):
    """启动期「.env 被环境变量压住」的判据：只在同名且取值不同时才报。

    判据直接比较进程环境变量与项目 .env，不依赖启动快照——因此不需要重捕获；
    与宿主预置变量的解耦由 conftest 的清变量夹具负责。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / ".env"

    def _shadowed(self, text: str) -> list[str]:
        self.project.write_text(text, encoding="utf-8")
        with patch.object(paths, "project_dotenv_path", return_value=self.project):
            return settings_env.env_shadowed_dotenv_keys(Settings)

    def test_reports_key_whose_env_value_differs(self) -> None:
        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}):
            self.assertEqual(self._shadowed("LOG_LEVEL=INFO\n"), ["LOG_LEVEL"])

    def test_same_value_is_not_reported(self) -> None:
        """同值覆盖取值没变，报出来只是噪音。"""
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}):
            self.assertEqual(self._shadowed("LOG_LEVEL=INFO\n"), [])

    def test_only_dotenv_is_not_reported(self) -> None:
        with _env_without("LOG_LEVEL"):
            self.assertEqual(self._shadowed("LOG_LEVEL=INFO\n"), [])

    def test_only_env_is_not_reported(self) -> None:
        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}):
            self.assertEqual(self._shadowed("SERVER_PORT=3001\n"), [])

    def test_lowercase_dotenv_key_still_matches(self) -> None:
        """大小写口径与解析一致：.env 里写小写键同样能认出来。"""
        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}):
            self.assertEqual(self._shadowed("log_level=INFO\n"), ["LOG_LEVEL"])

    def test_secret_keys_are_skipped(self) -> None:
        """密钥还有 keyring 层：解除环境变量也不会让 .env 生效，报它只会误导。"""
        with patch.dict(os.environ, {"AI_API_KEY": "sk-from-env"}):
            self.assertEqual(self._shadowed("AI_API_KEY=sk-from-dotenv\n"), [])

    def test_wheel_mode_reports_nothing(self) -> None:
        with (
            patch.object(paths, "project_dotenv_path", return_value=None),
            patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}),
        ):
            self.assertEqual(settings_env.env_shadowed_dotenv_keys(Settings), [])

    def test_unreadable_dotenv_only_underreports(self) -> None:
        """坏 .env 只漏报：读不了文件既不该抛错，也不该把键全报出来。"""
        self.project.write_bytes(b"LOG_LEVEL=\xff\xfe\n")
        with (
            patch.object(paths, "project_dotenv_path", return_value=self.project),
            patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}),
        ):
            self.assertEqual(settings_env.env_shadowed_dotenv_keys(Settings), [])


class ShadowedEnvWarningTest(unittest.TestCase):
    """main 侧聚合：装配后打一条 WARNING，只列键名，超长截断。"""

    _KEYS = (
        "LOG_LEVEL",
        "SERVER_PORT",
        "BACKFILL_HOURS",
        "IGNORE_SELF",
        "AI_MODEL",
        "AI_API_BASE",
        "MERGE_WINDOW_MINUTES",
        "POLL_INTERVAL_SECONDS",
        "DEDUP_EMBED_TOP_K",
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / ".env"

    def _run(self, env: dict[str, str], dotenv_text: str) -> tuple[list[str], str]:
        from briefdesk import main as main_mod

        self.project.write_text(dotenv_text, encoding="utf-8")
        with (
            patch.object(paths, "project_dotenv_path", return_value=self.project),
            patch.dict(os.environ, env),
            self.assertLogs("briefdesk.main", level="WARNING") as logs,
        ):
            keys = main_mod._warn_shadowed_env_keys()
        self.assertEqual(len(logs.output), 1, "应当只打一条聚合日志")
        return keys, logs.output[0]

    def test_single_warning_lists_key_names_and_hint(self) -> None:
        keys, message = self._run({"LOG_LEVEL": "DEBUG"}, "LOG_LEVEL=INFO\n")
        self.assertEqual(keys, ["LOG_LEVEL"])
        self.assertIn("LOG_LEVEL", message)
        self.assertIn("Get-ChildItem", message)
        self.assertNotIn("DEBUG", message, "只列键名，不得回显取值")

    def test_long_lists_are_truncated(self) -> None:
        env = {key: f"env-{index}" for index, key in enumerate(self._KEYS)}
        dotenv = "".join(f"{key}=file-{index}\n" for index, key in enumerate(self._KEYS))
        keys, message = self._run(env, dotenv)
        self.assertEqual(len(keys), len(self._KEYS))
        self.assertIn(f"等 {len(self._KEYS)} 项", message)

    def test_silent_when_nothing_is_shadowed(self) -> None:
        from briefdesk import main as main_mod

        self.project.write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
        with (
            patch.object(paths, "project_dotenv_path", return_value=self.project),
            patch.dict(os.environ, {"LOG_LEVEL": "INFO"}),
            self.assertNoLogs("briefdesk.main", level="WARNING"),
        ):
            self.assertEqual(main_mod._warn_shadowed_env_keys(), [])


class SchemaRebuildCountTest(StagedFileTestCase):
    """每次请求的全量 schema 构建次数固定，不随提交键数增长。

    失败模式：路由是 `async def` 而 schema 构建同步读盘——旧实现 PUT 对每个键
    各重建全量（白名单/规范化/回传 = 3K 次），多键保存期间事件循环整体停摆，
    SSE 与所有 API 一起卡住；GET 也把插件 schema 建两遍（非密钥项与密钥项各
    一遍）。计数直接钉构建入口（`_core_schema` 每次核心全量恰好跑一遍），
    比时间断言确定。回归位置即本类。
    """

    def setUp(self) -> None:
        super().setUp()
        # 与 EnvRoutesTest 同款同源 Origin（CSRF 中间件要求）；不继承该类——
        # 会把它的用例重复收集一遍
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def _patched_counts(self) -> tuple[dict[str, int], list[Any]]:
        counts = {"core": 0, "dynamic": 0}
        real_core = settings_routes._core_schema
        real_dynamic = settings_routes.get_settings_schema

        def _count_core() -> Any:
            counts["core"] += 1
            return real_core()

        def _count_dynamic() -> Any:
            counts["dynamic"] += 1
            return real_dynamic()

        return counts, [_count_core, _count_dynamic]

    def test_get_builds_core_and_plugin_schema_once(self) -> None:
        counts, (core, dynamic) = self._patched_counts()
        with (
            patch.object(settings_routes, "_core_schema", core),
            patch.object(settings_routes, "get_settings_schema", dynamic),
        ):
            res = self.client.get("/api/settings/env")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(counts["core"], 1, "GET 的核心 schema 必须恰好构建一次")
        self.assertEqual(counts["dynamic"], 1, "GET 的插件 schema 必须恰好构建一次")

    def _put_counts(self, items: dict[str, Any]) -> dict[str, int]:
        counts, (core, dynamic) = self._patched_counts()
        with (
            patch.object(settings_routes, "_core_schema", core),
            patch.object(settings_routes, "get_settings_schema", dynamic),
        ):
            res = self.client.put("/api/settings/env", json={"items": items})
        self.assertEqual(res.status_code, 200)
        return counts

    def test_put_build_count_independent_of_key_count(self) -> None:
        """一次成功 PUT 恒为「写前 + 写后」两份快照：与键数无关。

        回传阶段必须用提交后的文件状态重建（expected_* 语义），所以是 2 不是
        1；键数从 1 涨到 5 时构建数不得变化——这正是旧实现 3K 停摆的判别点。
        """
        one = self._put_counts({"LOG_LEVEL": "DEBUG"})
        self.assertEqual(
            one, {"core": 2, "dynamic": 2}, "PUT 应恰为写前/写后各构建一次"
        )
        five = self._put_counts(
            {
                "LOG_LEVEL": "INFO",
                "POLL_INTERVAL_SECONDS": "7",
                "MAX_CLASSIFY_TOKENS": "1200",
                "BACKFILL_HOURS": "24",
                "IGNORED_EXPIRY_HOURS": "48",
            }
        )
        self.assertEqual(
            five, {"core": 2, "dynamic": 2}, "构建次数不得随提交键数增长"
        )


class ModelRegistryContractTest(unittest.TestCase):
    """模型登记表的契约：登记只发生在生效时刻，渲染 schema 不得顺手登记。

    旧实现把「算快照」与「登记」焊死在一个函数里，而 PluginManager 的
    settings_schema() 遍历**全部已发现**插件（含禁用/未装配）去渲染预配置项——
    于是「打开一次设置页」就把未生效的模型冻进登记表；启动期聚合提示
    （消费 registered_models 的「本进程在用的模型集合」）随后拿渲染时刻的
    文件状态当运行事实。守卫用例见本类两条（回归位置）。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.staged_path = Path(self._tmp.name) / "settings.env"
        self._env_patch = patch.dict(
            os.environ, {"BRIEFDESK_SETTINGS_FILE": str(self.staged_path)}
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        # 进程级 dict：用例必须自恢复，泄漏会污染后续用例对登记集合的观察
        self._saved_sources = dict(settings_env._model_sources)
        self._saved_core = settings_env._core_sources
        self.addCleanup(self._restore_registry)

    def _restore_registry(self) -> None:
        settings_env._model_sources.clear()
        settings_env._model_sources.update(self._saved_sources)
        settings_env._core_sources = self._saved_core

    def test_rendering_schema_does_not_register_model(self) -> None:
        """未登记模型：渲染出 source 展示值，但不进登记表。"""
        from briefdesk.settings_schema import build_settings_schema

        class _ProbeModel(KeyringSettingsBase):
            threshold: int = 4

            model_config = SettingsConfigDict(env_prefix="REGPROBE_")

        self.assertNotIn(_ProbeModel, settings_env.registered_models())
        items = build_settings_schema(_ProbeModel, _ProbeModel(), running=True)
        probe = next(i for i in items if i["key"] == "REGPROBE_THRESHOLD")
        self.assertEqual(probe["source"], "default", "未登记模型按当前层序现算展示")
        self.assertNotIn(
            _ProbeModel,
            settings_env.registered_models(),
            "渲染 schema 不得顺手登记未生效模型（污染 registered_models 契约）",
        )

    def test_register_freezes_snapshot_until_re_registered(self) -> None:
        """登记即冻结：文件后续变化不改动已登记的运行快照。"""

        class _ProbeModel(KeyringSettingsBase):
            threshold: int = 4

            model_config = SettingsConfigDict(env_prefix="REGPROBE_")

        settings_env.register_model(_ProbeModel)
        self.staged_path.write_text("REGPROBE_THRESHOLD=9\n", encoding="utf-8")
        snapshot = settings_env.model_sources(_ProbeModel)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(
            snapshot["REGPROBE_THRESHOLD"],
            "default",
            "登记时刻即生效时刻——运行快照不随运行中改文件漂移",
        )
        self.assertEqual(
            settings_env.source_of("REGPROBE_THRESHOLD"),
            "override",
            "下次启动值（实时判定）仍随文件变化——两者必须是两个答案",
        )
        # 重新登记（模拟新的生效时刻）才会看到新层
        settings_env.register_model(_ProbeModel)
        refrozen = settings_env.model_sources(_ProbeModel)
        self.assertIsNotNone(refrozen)
        assert refrozen is not None
        self.assertEqual(refrozen["REGPROBE_THRESHOLD"], "override")


class RoleChannelEnvRoutesTest(StagedFileTestCase):
    """角色通道配置的上屏面：13 项中文文案/枚举 options/空并发继承/生效快照。"""

    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(
            srv.app,
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        )

    def test_role_fields_have_curated_copy_and_options(self) -> None:
        from briefdesk.config import (
            ROLE_JSON_MODE_VALUES,
            ROLE_REASONING_EFFORT_VALUES,
        )

        items = {
            item["key"]: item
            for item in self.client.get("/api/settings/env").json()["items"]
        }
        role_fields = {
            "AI_JUDGE_MODEL",
            "AI_JUDGE_API_BASE",
            "AI_JUDGE_JSON_MODE",
            "AI_JUDGE_REASONING_EFFORT",
            "AI_JUDGE_MAX_CONCURRENCY",
            "AI_GEN_MODEL",
            "AI_GEN_API_BASE",
            "AI_GEN_JSON_MODE",
            "AI_GEN_REASONING_EFFORT",
            "AI_GEN_MAX_CONCURRENCY",
            # 两把 role 密钥的文案也登记在覆盖层（密钥项由 secrets 面板消费）
            "AI_JUDGE_API_KEY",
            "AI_GEN_API_KEY",
            # 既有隐私开关也在这一层
            "AI_PSEUDONYMIZE_NAMES",
        }
        from briefdesk.server.routes_settings_env import _CORE_UI

        self.assertEqual(role_fields, set(_CORE_UI) & role_fields)
        for key in role_fields:
            if key in items:
                self.assertTrue(items[key]["label"], f"{key} 缺中文文案")

        for key in ("AI_JUDGE_JSON_MODE", "AI_GEN_JSON_MODE"):
            self.assertEqual(items[key]["type"], "select")
            self.assertEqual(items[key]["options"], list(ROLE_JSON_MODE_VALUES))
            self.assertIn("继承主通道", items[key]["emptyOptionLabel"])
        for key in ("AI_JUDGE_REASONING_EFFORT", "AI_GEN_REASONING_EFFORT"):
            self.assertEqual(items[key]["type"], "select")
            self.assertEqual(
                items[key]["options"], list(ROLE_REASONING_EFFORT_VALUES)
            )
        for key in ("AI_JUDGE_MAX_CONCURRENCY", "AI_GEN_MAX_CONCURRENCY"):
            self.assertEqual(items[key]["type"], "number")
            self.assertTrue(items[key]["allowEmptyInherit"])
            self.assertEqual(items[key]["min"], 0)
            self.assertIn("留空", items[key]["hint"])
        # 普通数字字段不得继承空值语义
        server_port = next(
            i
            for i in self.client.get("/api/settings/env").json()["items"]
            if i["key"] == "SERVER_PORT"
        )
        self.assertNotIn("allowEmptyInherit", server_port)

    def test_blank_role_concurrency_stages_and_means_inherit(self) -> None:
        res = self.client.put(
            "/api/settings/env",
            json={"items": {"AI_GEN_MAX_CONCURRENCY": ""}},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(read_staged(), {"AI_GEN_MAX_CONCURRENCY": ""})
        self.assertEqual(res.json()["items"]["AI_GEN_MAX_CONCURRENCY"]["staged"], "")
        # 下次启动解析为 None（继承主预算），不是 0（只有全局层）
        self.assertIsNone(
            res.json()["items"]["AI_GEN_MAX_CONCURRENCY"]["expected_value"]
        )
        # 普通数字字段仍拒绝空值（空不等于恢复默认）
        self.assertEqual(
            self.client.put(
                "/api/settings/env", json={"items": {"SERVER_PORT": ""}}
            ).status_code,
            422,
        )

    def test_invalid_role_enums_rejected_by_put(self) -> None:
        for key, value in (
            ("AI_JUDGE_JSON_MODE", "maybe"),
            ("AI_GEN_JSON_MODE", "ON"),
            ("AI_JUDGE_REASONING_EFFORT", "highest"),
            ("AI_JUDGE_MAX_CONCURRENCY", "-1"),
        ):
            self.assertEqual(
                self.client.put(
                    "/api/settings/env", json={"items": {key: value}}
                ).status_code,
                422,
                (key, value),
            )
        self.assertEqual(read_staged(), {})

    def test_invalid_role_enums_rejected_at_startup(self) -> None:
        from pydantic import ValidationError

        from briefdesk.config import Settings

        for kwargs in (
            {"AI_JUDGE_JSON_MODE": "maybe"},
            {"AI_GEN_REASONING_EFFORT": "highest"},
            {"AI_JUDGE_MAX_CONCURRENCY": "-1"},
        ):
            with self.assertRaises(ValidationError):
                # kwargs 形态是动态键，mypy 无法对 pydantic __init__ 的重载收窄
                Settings(_env_file=[], **cast("Any", kwargs))

    def test_ai_channels_snapshot_has_no_secret(self) -> None:
        data = self.client.get("/api/settings/env").json()
        channels = data["aiChannels"]
        self.assertEqual(set(channels), {"judge", "gen"})
        serialized = json.dumps(channels, ensure_ascii=False)
        for forbidden in ('"api_key"', "sk-", "Bearer"):
            self.assertNotIn(forbidden, serialized)
        for entry in channels.values():
            self.assertEqual(
                set(entry),
                {
                    "active",
                    "model",
                    "api_endpoint",
                    "model_inherited",
                    "api_base_inherited",
                    "json_mode",
                    "reasoning_effort",
                    "max_concurrency",
                    "concurrency_state",
                    "has_api_key",
                },
            )
            self.assertIn(entry["concurrency_state"], ("unset", "inherit", "explicit"))
        # 未配置时两个角色都不激活：启动快照如实说明回退主通道
        self.assertFalse(channels["judge"]["active"])
        self.assertFalse(channels["gen"]["active"])

    def test_ai_channels_show_effective_role_config(self) -> None:
        """角色配置写入后快照显示生效值；端点去掉凭据与 query。"""
        from briefdesk.config import config

        original_fields = set(config.model_fields_set)
        with (
            patch.object(config, "ai_judge_model", "judge-model"),
            patch.object(
                config,
                "ai_judge_api_base",
                "https://judge.invalid/v1?token=secret#frag",
            ),
            patch.object(config, "ai_judge_max_concurrency", 2),
            patch.object(config, "__pydantic_fields_set__", set()),
        ):
            channels = self.client.get("/api/settings/env").json()["aiChannels"]
        config.__pydantic_fields_set__ = original_fields
        judge = channels["judge"]
        self.assertTrue(judge["active"])
        self.assertEqual(judge["model"], "judge-model")
        self.assertFalse(judge["model_inherited"])
        self.assertEqual(judge["api_endpoint"], "https://judge.invalid/v1")
        self.assertNotIn("secret", judge["api_endpoint"])
        self.assertNotIn("?", judge["api_endpoint"])
        self.assertEqual(judge["concurrency_state"], "explicit")
        self.assertEqual(judge["max_concurrency"], 2)
