"""wheel 冒烟：构建 → 资源清单断言 → 全新 venv 非 editable 安装 → 真进程启动 + HTTP 探活 + 真实写入。

为什么单独成脚本、只在 CI 的独立 job 跑：它要建临时 venv、装 wheel、起真服务并触发写入，
分钟级且与构建强耦合；放进 pytest 会给「跑测试」引入「先能构建」的隐式前置。

索引安装模式（--install-from testpypi / pypi，可加 --from-sdist）跳过构建、直接验发布物：默认装索引
上的 wheel，加 --from-sdist 则用 --no-binary 强制走 sdist 并在本地构建——纯 Python 包 pip 默认只选
wheel，不强制就永远测不到源码分发那条路（sdist 少带运行时资源、从 sdist 重建的 wheel 与直接构建的
不一致，都只在它上面暴露）。

验收要点（每步都对应一种「装完 wheel 才发现」的失败）：
1. 只构建到临时目录并锁定唯一 wheel——复用 dist/ 会累积旧包，装到上一个版本也能通过；
2. wheel 内数据成员与期望集合双向相等（多出即失败：reports/、*.fromweb.json、.tmp/ 混入）；
3. 应用进程用**白名单**环境启动：黑名单会随新配置项失效，继承来的 DB_PATH/PLUGINS
   足以让「默认库落在临时目录」「插件来自 wheel」这类断言失真；
4. 启动、HTTP 断言与真实写入（配置保存 / 用例导出 / 基准 runner）分开断言，
   只发 GET 证明不了写入隔离；
5. 结束校验 site-packages 无新增库/配置/报告，且临时 data/cache 目录确实被使用；
6. 真实用户缓存目录按**前后快照对比**（相对路径 → size + mtime_ns）判泄漏——存在性断言
   在任何用过的机器上都会必然失败，只有干净 runner 才碰巧成立；
7. 安装级别名注册表用虚构身份真登记一次：落点必须是注入的用户数据目录，安装目录零产物。
"""

import argparse
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from packaging.markers import default_environment
from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parent.parent

#: 索引上的项目名：--install-from testpypi / pypi 时用它查元数据与安装
PROJECT_NAME = "briefdesk"

#: 依赖始终走正式 PyPI；本包按 --install-from 指定的索引取（两段式，每段只对一个索引）
PYPI_INDEX = "https://pypi.org/simple/"

#: 索引端点。来源判定用 `simple` 拼出的 pip 索引行（见 assert_index_install_log），
#: 不靠下载主机名：pip 对 sdist 只打印文件名（`Downloading briefdesk-0.1.0.tar.gz`），
#: CDN 主机名只在一部分产物上出现——正式发布时实测会假红。
INDEXES = {
    "testpypi": {
        "simple": "https://test.pypi.org/simple/",
        "json": "https://test.pypi.org/pypi",
    },
    "pypi": {
        "simple": "https://pypi.org/simple/",
        "json": "https://pypi.org/pypi",
    },
}

#: 上传成功到索引可见之间有秒级延迟：取元数据时等待而不是立刻失败——否则失败信息指向
#: 「版本不存在」，掩盖真正的发布结果。等待上限同时也是「版本根本没上传」的暴露时间。
INDEX_WAIT_SECONDS = 300.0

if str(REPO) not in sys.path:
    # 直跑时 sys.path[0] 是 scripts/：包路径需显式补，否则 scripts.runtime_manifest 导不到
    sys.path.insert(0, str(REPO))

from scripts.runtime_manifest import (
    expected_data_members,
    vendor_expected_members,
)
from scripts.smoke_process import SmokeCommandError, SmokeCommands

#: 非数据成员：dist-info、包内模块（.py 另由「必须落在真实包目录内」约束兜底），
#: 以及随包分发的上游镜像——镜像整棵树的存在性由 assert_manifest 里的清单断言负责，
#: 不参与「数据成员集合」比对（整棵树进比对会要求把 105 个模块文件也登记成数据资源）。
ALLOWED_NON_DATA = (
    "briefdesk-*.dist-info/*",
    "briefdesk/*.py",
    "weflow_sdk/**",
    "qqflow_sdk/**",
)

#: 应用进程只继承这些宿主变量：黑名单会随新配置项失效，白名单把「继承来的外部配置」
#: 一次性挡在门外（DB_PATH / PLUGINS / PLUGIN_PATH / PYTHONPATH / BRIEFDESK_* 都不在其中）。
ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL",
)


class SmokeFailure(RuntimeError):
    """冒烟失败：携带可直接定位的说明。"""


def log(message: str) -> None:
    print(f"[wheel-smoke] {message}", flush=True)


#: 装到 venv 之后跑辅助片段时，必须确保导入的是**安装的包**：`python -c` 与 `python -m`
#: 都会把 cwd 放到 sys.path 首位，若 cwd 是仓库目录就会导入源码树——「wheel 里缺资源」
#: 这类问题会被源码树掩盖（本冒烟就曾因此把源码树当成被测对象）。非仓库 cwd + 显式断言双保险。
INSTALLED_GUARD = (
    "import briefdesk, pathlib; "
    "_p = pathlib.Path(briefdesk.__file__).resolve(); "
    "assert 'site-packages' in _p.parts, f'导入到了非安装路径: {_p}'; "
)

#: 版本探测片段：必须**带 INSTALLED_GUARD 且在非仓库 cwd 下执行**——仓库里 `python -m build`
#: 留下的 briefdesk.egg-info 会被 importlib.metadata 当成同名分发包，把发布版本读成仓库的静态
#: 版本号（实测把 0.1.0.dev1 读成 0.1.0），断言结果于是随构建残留漂移。
VERSION_PROBE = INSTALLED_GUARD + "import importlib.metadata as m; print(m.version('briefdesk'))"

#: 真实默认缓存目录探针：只导入 briefdesk.paths（纯路径计算，不建目录）。
#: 不得触碰 supervisor/config——那会连带构造 Settings、访问真实钥匙串与 .env，
#: 探针本身就成了它要防的泄漏源。形态守卫见 tests/test_wheel_smoke_lifecycle.py
#: （文本守卫：钉住「只 import paths」这一形态，行为由冒烟主链路覆盖）。
RUNTIME_DIR_PROBE = (
    INSTALLED_GUARD + "import briefdesk.paths as _p; print(_p.benchmark_runs_dir())"
)

#: 安装态别名注册表探针：显式导入两个新模块，用虚构身份真登记一次，再报告
#: 注册表落点与安装目录内的泄漏文件。输出带 `PSEUDONYM-OK ` 前缀的 JSON 行，
#: 由 assert_pseudonym_isolation 判定——只认标记，不把一次性 `-c` 进程的
#: stderr 噪音（ResourceWarning 等）当失败信号。
PSEUDONYM_PROBE = (
    INSTALLED_GUARD
    + "import asyncio, json, pathlib\n"
    "import briefdesk\n"
    "from briefdesk import ai_egress, pseudonym\n"
    "assert ai_egress.is_local_endpoint('http://127.0.0.1:9/v1') is True\n"
    "assert ai_egress.is_local_endpoint('https://api.example.invalid/v1') is False\n"
    "p = pseudonym.get_pseudonymizer()\n"
    "key = pseudonym.person_identity_key(source='smoke', sender_id='smoke-sender', "
    "session_id='smoke-session', display_name='smoke-name')\n"
    "alias = asyncio.run(p.alias_for('person', key, 'smoke-name'))\n"
    "assert alias.startswith(pseudonym.ALIAS_PERSON_PREFIX), alias\n"
    "registry = json.loads(p.registry_file.read_text(encoding='utf-8'))\n"
    "assert alias in registry['aliases'].values(), alias\n"
    "pkg_root = pathlib.Path(briefdesk.__file__).resolve().parent\n"
    "leaks = sorted(\n"
    "    str(path.relative_to(pkg_root))\n"
    "    for path in pkg_root.rglob('*')\n"
    "    if path.is_file()\n"
    "    and (path.parent.name == 'pseudonym'\n"
    "         or path.name in {'mapping.json', 'mapping.lock'}\n"
    "         or path.suffix == '.tmp')\n"
    ")\n"
    "print('PSEUDONYM-OK ' + json.dumps({\n"
    "    'registry': str(p.registry_file),\n"
    "    'exists': p.registry_file.is_file(),\n"
    "    'installed': leaks,\n"
    "}))\n"
)


JOURNAL_PROBE = (
    INSTALLED_GUARD
    + "import json, pathlib\n"
    "import briefdesk\n"
    "from platformdirs import user_data_dir\n"
    "from briefdesk import paths\n"
    "from briefdesk.plugins.rag.journal import RagJournal\n"
    "default_root = user_data_dir('briefdesk', appauthor=False)\n"
    "journal = RagJournal(paths.user_data_dir() / 'data' / 'smoke.sqlite')\n"
    "journal.record([('smoke', 'fictional-message')])\n"
    "assert journal.read() == [('smoke', 'fictional-message', 1)]\n"
    "journal.ack([('smoke', 'fictional-message')])\n"
    "assert journal.read() == []\n"
    "pkg_root = pathlib.Path(briefdesk.__file__).resolve().parent\n"
    "leaks = sorted(str(path.relative_to(pkg_root)) for path in pkg_root.rglob('*')\n"
    "    if path.is_file() and (path.name == 'pending.json' or path.name == 'lease'\n"
    "    or path.name.startswith('pending.corrupt-')))\n"
    "print('JOURNAL-OK ' + json.dumps({'path': str(journal.path),\n"
    "    'exists': journal.path.is_file(), 'installed': leaks, 'default_root': default_root}))\n"
)


def run(
    cmd: list[str], *, env: dict[str, str] | None = None, timeout: int = 900, cwd: Path | None = None
) -> str:
    """执行外部命令；非零退出即失败（输出附在异常里）。

    命令在 SmokeCommands 的所有权管理下执行（许可包装 + 文件日志 + 原子状态），
    输出统一按 UTF-8 读。不用管道捕获：孙进程继承管道写端会让超时后的读取
    一直挂到孙进程退出（冒烟进程树层层嵌套，一处挂住拖死整个 job）。
    命令根目录在 main 里创建并注入；直接调用本函数（测试）时退化为一次性的
    模块级容器。
    """
    commands = _commands_for_run()
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    output = commands.run(
        cmd, env=child_env, timeout=timeout, cwd=cwd if cwd is not None else REPO
    )
    return output


# main 里创建的命令容器（run/start_app 共用）；测试可用 _active_commands 注入。
# 直接调用 run()（脚本外/测试）时惰性建一次性容器，全部命令仍被所有权管理。
_default_commands: SmokeCommands | None = None
_active_commands: SmokeCommands | None = None


def _commands_for_run() -> SmokeCommands:
    global _default_commands
    if _active_commands is not None:
        return _active_commands
    if _default_commands is None:
        # 进程内一次性容器：目录带 PID，避免同机多次运行共享同一命令根
        _default_commands = SmokeCommands(
            Path(tempfile.gettempdir()) / f"briefdesk-smoke-commands-{os.getpid()}"
        )
    return _default_commands


def free_port() -> int:
    """取一个空闲端口：固定 3000 在 CI/开发机上可能被占用。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http(
    url: str,
    *, method: str = "GET", payload: dict | None = None, origin: str | None = None, timeout: float = 10.0
) -> tuple[int, str]:
    """发一个请求，返回 (状态码, 文本)；HTTP 错误码不抛异常（断言用）。"""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    if origin is not None:
        request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        # 服务还没起来（ConnectionRefused）——就绪轮询靠这个分支继续重试
        return 0, ""


def app_env(*, data_dir: Path, cache_dir: Path, settings_file: Path, port: int) -> dict[str, str]:
    """被测应用进程的环境：白名单宿主变量 + 测试专用注入值。"""
    env = {key: value for key, value in os.environ.items() if key in ENV_ALLOWLIST}
    env.update(
        {
            "BRIEFDESK_DATA_DIR": str(data_dir),
            "BRIEFDESK_CACHE_DIR": str(cache_dir),
            "BRIEFDESK_SETTINGS_FILE": str(settings_file),
            "BRIEFDESK_KEYRING": "0",  # 不触碰当前用户的系统凭据
            "SERVER_PORT": str(port),
            "LOG_LEVEL": "WARNING",
            "AI_API_KEY": "smoke-not-a-real-key",
            "AI_API_BASE": "http://127.0.0.1:9/v1",  # 不可达：任何真实调用都立刻失败
            "EMBED_API_BASE": "",  # 显式禁用嵌入，避免预热访问外部服务
            "PLUGINS": '["benchmark"]',  # benchmark 可选：不显式启用就跑不了基准步骤
            # 应用入口没像 benchmark 入口那样重配 stdout，CI 的 cp1252 控制台上打中文
            # 日志会在编码处炸；这里钉死 UTF-8，与 wait_ready 读 app.log 的口径一致
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def build_wheel(out_dir: Path) -> Path:
    log(f"构建 wheel → {out_dir}")
    run([sys.executable, "-m", "build", "--wheel", "--outdir", str(out_dir)], timeout=900)
    wheels = sorted(out_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise SmokeFailure(f"期望恰好一个 wheel，实际 {len(wheels)} 个: {[w.name for w in wheels]}")
    return wheels[0]


def expected_manifest() -> list[str]:
    """期望集合：scripts/runtime_manifest.py（与 sdist 检查共用同一份登记）。"""
    return expected_data_members()


def assert_manifest(wheel: Path) -> None:
    import fnmatch

    names = [name.replace("\\", "/") for name in zipfile.ZipFile(wheel).namelist()]
    data = [name for name in names if not any(fnmatch.fnmatch(name, p) for p in ALLOWED_NON_DATA)]
    expected = expected_manifest()
    extra = sorted(set(data) - set(expected))
    missing = sorted(set(expected) - set(data))
    if extra or missing:
        raise SmokeFailure(f"wheel 资源与期望集合不一致：多出 {extra}，缺失 {missing}")
    # 集合比对只覆盖本仓资源：vendor 整棵树按非数据成员处理（见 ALLOWED_NON_DATA
    # 的说明）。镜像的存在性必须单独断言——只做集合互比时，两侧一起漏就抓不到，
    # 而「随包分发」正是 vendor 的唯一目的。
    vendor_missing = sorted(set(vendor_expected_members()) - set(names))
    if vendor_missing:
        raise SmokeFailure(
            f"wheel 缺少随包分发的 vendor 成员 {len(vendor_missing)} 项：{vendor_missing[:5]}"
        )
    for member in ("METADATA", "RECORD", "WHEEL"):
        if not any(name.endswith(f".dist-info/{member}") for name in names):
            raise SmokeFailure(f"dist-info 缺 {member}")
    dirs_with_init = {name.rsplit("/", 1)[0] for name in names if name.endswith("/__init__.py")}
    stray = [
        name for name in names if name.endswith(".py") and name.rsplit("/", 1)[0] not in dirs_with_init
    ]
    if stray:
        raise SmokeFailure(f".py 出现在非包目录: {stray}")
    log(f"资源清单通过：{len(data)} 个数据成员；vendor 成员 {len(vendor_expected_members())} 项齐全")


def make_venv(tmp: Path) -> Path:
    """系统临时目录里的全新 venv（不继承仓库里的任何 editable 安装）。"""
    venv = tmp / "venv"
    run([sys.executable, "-m", "venv", str(venv)], timeout=600)
    return venv


def venv_python(venv: Path) -> Path:
    candidate = venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    if not candidate.exists():
        raise SmokeFailure(f"venv 内找不到解释器: {candidate}")
    return candidate


def console_script(venv: Path) -> Path:
    """console script 绝对路径：验证 entry point 与 uvicorn 启动路径，而不是 python -m。"""
    script = venv / ("Scripts" if os.name == "nt" else "bin") / ("briefdesk.exe" if os.name == "nt" else "briefdesk")
    if not script.exists():
        raise SmokeFailure(f"venv 内找不到 console script: {script}")
    return script


def install_wheel(venv: Path, wheel: Path) -> None:
    python = venv_python(venv)
    log("安装 wheel（非 editable）")
    run([str(python), "-m", "pip", "install", "--quiet", str(wheel)], timeout=900)


def index_metadata(url: str, *, timeout: float | None = None, interval: float = 10.0) -> dict:
    """取索引元数据；404 视为「还没挂出来」并重试到超时。

    为什么必须重试：验证通常紧跟着上传执行，而索引从上传到可见有秒级延迟。立刻就失败时
    报的是「版本不存在」，读的人会去查发布是否成功——真正的失败点（索引延迟）被掩盖了。
    只有 404 重试：其它错误（网络、5xx）立刻抛出，重试只会拖长定位时间。
    """
    # 上限在调用时求值：写成默认参数会在 import 期冻结，测试与环境变量都改不动它
    limit = INDEX_WAIT_SECONDS if timeout is None else timeout
    deadline = time.monotonic() + limit
    attempt = 0
    while True:
        attempt += 1
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise SmokeFailure(f"读取 {url} 失败：HTTP {error.code}") from error
            last_error = "HTTP 404（该索引上还没有这个版本？）"
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as error:
            raise SmokeFailure(f"读取 {url} 失败：{error}") from error
        if time.monotonic() >= deadline:
            raise SmokeFailure(
                f"读取 {url} 失败：等待 {limit:.0f}s（{attempt} 次探测）后仍不可用——{last_error}"
            )
        time.sleep(interval)


def published_requirements(version: str, *, index: str) -> list[str]:
    """从**目标索引**的元数据取该版本的运行时依赖（按 marker 过滤掉 extra 行）。

    依赖清单取自索引而不是本地 pyproject：装的就是发布物声明的依赖，本地文件改了而没
    重新发布时，这里能立刻暴露差异。索引延迟由 index_metadata 兜住（上传后紧接着验证的场景）。
    """
    url = f"{INDEXES[index]['json']}/{PROJECT_NAME}/{version}/json"
    payload = index_metadata(url, timeout=INDEX_WAIT_SECONDS)
    requires = payload.get("info", {}).get("requires_dist") or []
    # extra == "ocr"/"dev" 这类 marker 在未请求 extra 时求值为假——不装可选重依赖
    # packaging 把 default_environment() 标成 TypedDict(Environment)，展开成 dict[str, str]
    # 会被 mypy 拒（值为 object）；显式复制并补上未请求 extra 时的空值
    environment: dict[str, str] = {
        key: str(value) for key, value in default_environment().items()
    }
    environment["extra"] = ""
    runtime: list[str] = []
    for raw in requires:
        requirement = Requirement(raw)
        if requirement.marker is not None and not requirement.marker.evaluate(environment):
            continue
        runtime.append(str(requirement))
    return runtime


def build_requirements() -> list[str]:
    """构建后端下限取自 pyproject 的 `build-system.requires`，不写死常量。

    为什么必须同源：关掉构建隔离后 pip **不校验** `build-system.requires`，装到偏旧的后端
    照样构建成功——例如 PEP 639 所需的 `setuptools>=77` 被漏掉时，从 sdist 重建的 wheel
    元数据与直接构建的不同，而资源集合断言恰好看不出来（成员名一致）。空列表说明读取路径
    失效，此时必须显式失败，不能让构建悄悄用默认后端。
    """
    payload = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    requires = payload.get("build-system", {}).get("requires") or []
    return [str(item) for item in requires]


def index_install_command(python: Path, version: str, *, index: str, from_sdist: bool) -> list[str]:
    """装**本包**的命令（依赖已由调用方从 PyPI 装好，所以 --no-deps）。

    from_sdist 的三个开关各有理由，缺一个都会静默失效：
    - `--no-binary` **只限定本包**：`:all:` 会把运行时依赖也拖去源码构建，既慢又会把依赖的
      构建失败算到本包头上；
    - `--no-cache-dir`：**实测**（pip 26.1.2）HTTP 缓存里有同名 wheel 时，pip 会直接
      `Using cached briefdesk-…-py3-none-any.whl`，`--no-binary` 形同虚设——源码路径被静默
      跳过，而资源断言照样全绿。缓存只对本包这一步关掉，依赖那步仍走缓存；
    - `--no-build-isolation`：隔离环境解析 `build-system.requires` 用的仍是当前索引，等于
      把该索引上的同名包拉进构建环境——构建后端改由调用方先从 PyPI 预装。
    """
    command = [
        str(python), "-m", "pip", "install", "--no-deps", "-v",
        "--index-url", INDEXES[index]["simple"],
    ]
    if from_sdist:
        command += ["--no-binary", PROJECT_NAME, "--no-cache-dir", "--no-build-isolation"]
    command.append(f"{PROJECT_NAME}=={version}")
    return command


def _package_log_excerpt(output: str, limit: int = 4) -> str:
    """失败时给出能直接定位的行：pip 的 `Using cached …whl` 就藏在这些行里。"""
    interesting = [
        line.strip()
        for line in output.splitlines()
        if "briefdesk" in line or "Downloading" in line or "Using cached" in line
    ]
    return " | ".join(interesting[:limit]) or output.strip()[-200:]


def assert_index_install_log(output: str, version: str, *, index: str, from_sdist: bool) -> None:
    """日志必须证明「从哪个索引、拿了哪件产物」，而不只是「装成功了」。

    两类静默失败只能靠日志抓：
    - 纯 Python 包 pip 默认选 wheel：不比对产物名，`--from-sdist` 被跳过后冒烟依旧全绿，
      「sdist 少带运行时资源」这类问题永远看不到；
    - 来源必须与目标索引一致：正式索引的验证若混进试发索引的下载，等于没验发布物。
      判据取 pip 必然打印的 `Looking in indexes: <url>` 行，且**带前缀整体比对**——
      `test.pypi.org/simple/` 以 `pypi.org/simple/` 结尾，裸子串判定会互相包含。
    """
    if from_sdist:
        artifact_lines = [
            line for line in output.splitlines() if f"{PROJECT_NAME}-{version}.tar.gz" in line
        ]
        artifact = "源码分发包"
    else:
        artifact_lines = [
            line
            for line in output.splitlines()
            if f"{PROJECT_NAME}-{version}-" in line and ".whl" in line
        ]
        artifact = "wheel"
    if not artifact_lines:
        raise SmokeFailure(
            f"安装日志里没有 {PROJECT_NAME}-{version} 的{artifact}记录——pip 可能选了另一件产物"
            f"（日志片段：{_package_log_excerpt(output)}）"
        )
    if from_sdist and "Building wheel for" not in output:
        raise SmokeFailure(
            "安装日志里没有本地构建记录——源码包可能被换成了现成 wheel"
            f"（日志片段：{_package_log_excerpt(output)}）"
        )
    index_line = f"Looking in indexes: {INDEXES[index]['simple']}"
    if index_line not in output:
        raise SmokeFailure(
            f"安装日志里没有「{index_line}」——无法证明包来自 {index}"
            f"（日志片段：{_package_log_excerpt(output)}）"
        )
    if index == "pypi" and "test.pypi.org" in output:
        raise SmokeFailure("安装日志里出现 test.pypi.org——正式索引的验证混进了试发索引")


def install_from_index(
    python: Path, version: str, *, index: str, from_sdist: bool = False, cwd: Path | None = None
) -> None:
    """从指定索引装该索引上的发布物：**两段式，每段只对一个索引**（依赖始终走正式 PyPI）。

    为什么不用「目标索引 + --extra-index-url pypi」一步装：pip 会把两个索引合并后取
    最高版本，而 TestPyPI 上存在别人试传的同名依赖（实测 fastapi 1.0 稳定版 vs 正式 PyPI
    的 0.142.x），依赖会被影子化成残缺 sdist，构建直接失败。两段式每段只有一个索引，
    混淆不可能发生，且「包来自哪个索引」的日志断言才有意义。

    from_sdist=True 走源码分发包：装的是 sdist、构建在本地发生（理由见 index_install_command
    与 assert_index_install_log）。

    cwd 是**探测版本时的工作目录**，必须由调用方给一个非仓库目录：`python -c` 把 cwd 放进
    sys.path 首位，仓库根的 briefdesk.egg-info 会让 importlib.metadata 读到那个版本（见 VERSION_PROBE）。
    """
    source = "源码分发" if from_sdist else "wheel"
    log(f"从 {index} 安装 {PROJECT_NAME}=={version}（依赖走 PyPI，本包走 {index}，{source}路径）")
    requires = published_requirements(version, index=index)
    if requires:
        log(f"先装 {len(requires)} 条运行时依赖（--index-url {PYPI_INDEX}）")
        run(
            [str(python), "-m", "pip", "install", "--index-url", PYPI_INDEX, *requires],
            timeout=1800,
        )
    if from_sdist:
        backend = build_requirements()
        if not backend:
            raise SmokeFailure("pyproject.toml 的 build-system.requires 为空——无法预装构建后端")
        log(f"预装构建后端：{' '.join(backend)}（--index-url {PYPI_INDEX}）")
        run(
            [str(python), "-m", "pip", "install", "--index-url", PYPI_INDEX, *backend],
            timeout=600,
        )
    out = run(
        index_install_command(python, version, index=index, from_sdist=from_sdist), timeout=900
    )
    assert_index_install_log(out, version, index=index, from_sdist=from_sdist)
    run([str(python), "-m", "pip", "check"], timeout=300)  # 依赖闭包自洽（缺依赖即失败）
    installed = run(
        [str(python), "-c", VERSION_PROBE],
        timeout=120,
        cwd=cwd or Path(tempfile.gettempdir()),
    ).strip()
    if installed != version:
        raise SmokeFailure(f"安装版本不符：期望 {version}，实际 {installed}")
    log(f"来源、版本与依赖闭包断言通过：{installed} 来自 {index}（{source}路径）")


def assert_installed_resources(python: Path, cwd: Path) -> None:
    """装完按与 wheel 冒烟同一份期望集合核对磁盘资源（多出与缺失都失败）。

    源码安装与 wheel 安装共用这一份断言：sdist 少了运行时资源时，缺项就在这里暴露。

    cwd 必须是**非仓库目录**：`python -c` 把 cwd 放 sys.path 首位，仓库根会让导入落到
    源码树，于是源码树里那些「不进包」的文件（plugins/benchmark/README.md、图标清单等）
    会被算成「多出」——反过来也会掩盖 wheel 真正缺资源。
    """
    code = (
        INSTALLED_GUARD
        + "import json, pathlib, briefdesk\n"
        "root = pathlib.Path(briefdesk.__file__).resolve().parent.parent\n"
        "files = sorted(\n"
        "    p.relative_to(root).as_posix()\n"
        "    for p in root.glob('briefdesk/**/*')\n"
        "    if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.py'\n"
        ")\n"
        "print(json.dumps(files))\n"
    )
    installed = set(json.loads(run([str(python), "-c", code], timeout=120, cwd=cwd)))
    expected = set(expected_manifest())
    extra, missing = sorted(installed - expected), sorted(expected - installed)
    if extra or missing:
        raise SmokeFailure(f"安装后的资源与期望集合不一致：多出 {extra}，缺失 {missing}")
    log(f"资源断言通过：{len(installed)} 个数据文件来自安装的包")


def assert_vendor_importable(python: Path, cwd: Path) -> None:
    """vendor SDK 的随包可达性与公共形状断言：装完能导入、形状对。

    运行期的真实消费者是两插件的 `_api()`（vendor Client），本断言只做
    分发侧验证——不碰任何运行期数据通路，也不碰上游公共面口径。断言走
    **模块路径**（weflow_sdk.client._REFUSAL_STATES 只在模块层可达，包顶层
    刻意不再导出——为这条断言去上游加再导出会改动已登记的公共面并触发
    重新 split/re-vendor，得不偿失）。

    辅助进程里构造 Client 会创建 httpx.AsyncClient：必须显式 aclose()，
    且**不把 stderr 当失败信号**（一次性 -c 进程退出时可能打
    ResourceWarning: unclosed 一类噪音，判据只有退出码与 stdout 标记）。
    """
    code = (
        INSTALLED_GUARD
        + "import json\n"
        "import asyncio\n"
        "import weflow_sdk, qqflow_sdk\n"
        "import weflow_sdk.client as wf_client\n"
        "assert 'account_conflict' in wf_client._REFUSAL_STATES\n"
        "assert hasattr(qqflow_sdk, 'StatusError') or hasattr(qqflow_sdk, 'Client')\n"
        "assert 'event' in qqflow_sdk.MessageEvent.model_fields\n"
        "import weflow_sdk.generated.weflow_sdk as wf_gen\n"
        "async def _ctor_check():\n"
        "    c = weflow_sdk.Client('http://127.0.0.1:1', 'x')\n"
        "    await c.aclose()\n"
        "asyncio.run(_ctor_check())\n"
        "for pkg in ('weflow_sdk', 'qqflow_sdk'):\n"
        "    spec_path = __import__(pkg).__file__\n"
        "    import pathlib\n"
        "    p = pathlib.Path(spec_path).parent / 'generated' / 'spec.json'\n"
        "    doc = json.loads(p.read_text(encoding='utf-8'))\n"
        "    assert doc.get('components', {}).get('schemas'), f'{pkg}: spec.json 无 schemas'\n"
        "print('VENDOR-OK')\n"
    )
    out = run([str(python), "-c", code], timeout=180, cwd=cwd)
    if "VENDOR-OK" not in out:
        raise SmokeFailure(f"vendor SDK 导入/形状断言未通过（输出缺标记）: {out[-300:]}")
    log("vendor 消费者断言通过：两包可导入、拒绝词表/事件形状/spec 齐全")


def assert_pseudonym_isolation(python: Path, cwd: Path, data_dir: Path) -> None:
    """安装态守卫：两个新模块可导入、别名登记落在注入的数据目录、安装目录零泄漏。

    为什么单列一步：别名注册表是**安装级**状态，它的失败模式恰好绕过其余断言——
    写进 site-packages 时资源清单（只比非 `.py` 数据文件）与应用启动都看不出来，
    写进真实用户数据目录时冒烟自身就成了污染源。所以用虚构身份真登记一次，落点
    才算有证据：注册表路径必须等于注入目录下的 `pseudonym/mapping.json`，安装目录
    里不得出现任何 `pseudonym/` 产物、锁文件或写盘临时文件。

    环境取宿主白名单 + 三个注入项：`BRIEFDESK_DATA_DIR` 指向本次临时目录，
    `BRIEFDESK_KEYRING=0` 不碰当前用户的系统凭据（`telemetry.record` 经 config 读
    开关，构造 Settings 会访问钥匙串）。cwd 必须是非仓库目录，理由同其余探针：
    `python -c` 会把 cwd 放到 `sys.path` 首位，仓库根会让导入落到源码树。
    """
    env = {key: value for key, value in os.environ.items() if key in ENV_ALLOWLIST}
    env.update(
        {
            "BRIEFDESK_DATA_DIR": str(data_dir),
            "BRIEFDESK_KEYRING": "0",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    out = run([str(python), "-c", PSEUDONYM_PROBE], env=env, timeout=180, cwd=cwd)
    marker = next(
        (line for line in reversed(out.splitlines()) if line.startswith("PSEUDONYM-OK ")),
        None,
    )
    if marker is None:
        raise SmokeFailure(f"别名注册表探针未输出标记（导入或登记失败）: {out[-300:]}")
    try:
        payload = json.loads(marker[len("PSEUDONYM-OK ") :])
    except ValueError as error:
        raise SmokeFailure(f"别名注册表探针标记后的 JSON 非法: {marker[-300:]}") from error
    expected = data_dir / "pseudonym" / "mapping.json"
    registry = Path(str(payload.get("registry", "")))
    if registry != expected:
        raise SmokeFailure(
            f"别名注册表落点不符：期望 {expected}，实际 {registry}（BRIEFDESK_DATA_DIR 未生效？）"
        )
    if payload.get("exists") is not True:
        raise SmokeFailure(f"别名注册表未落盘：{registry}")
    installed = payload.get("installed") or []
    if installed:
        raise SmokeFailure(
            f"安装目录出现别名注册表产物: {installed[:5]}（应写用户数据目录，不是 site-packages）"
        )
    log(f"安装态守卫通过：别名登记落在 {registry.parent}，安装目录零泄漏")


def _rag_leak_present(root: Path) -> bool:
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            if directory == root:
                return False
            raise
        with entries:
            for entry in entries:
                if entry.is_file():
                    return True
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
    return False


def assert_journal_isolation(python: Path, cwd: Path, data_dir: Path) -> None:
    """真写索引侧车，默认落点使用测试独占目录，避免应用并发写入造成误报。"""
    import hashlib

    env = {key: value for key, value in os.environ.items() if key in ENV_ALLOWLIST}
    platform_root = cwd / "journal-platform-default"
    env["WIN_PD_OVERRIDE_LOCAL_APPDATA" if os.name == "nt" else "XDG_DATA_HOME"] = str(platform_root)
    default_root = Path(run(
        [str(python), "-c", "from platformdirs import user_data_dir; print(user_data_dir('briefdesk', appauthor=False))"],
        env=env, timeout=120, cwd=cwd,
    ).strip())
    if not default_root.resolve().is_relative_to(platform_root.resolve()):
        raise SmokeFailure(f"子进程平台默认根未落在测试独占目录：{default_root}")
    env.update(BRIEFDESK_DATA_DIR=str(data_dir), BRIEFDESK_KEYRING="0", PYTHONIOENCODING="utf-8")
    probe_error: BaseException | None = None
    try:
        output = run([str(python), "-c", JOURNAL_PROBE], env=env, timeout=180, cwd=cwd)
    except BaseException as error:
        probe_error = error
        raise
    finally:
        try:
            leaked = _rag_leak_present(default_root / "rag")
        except OSError as inspection_error:
            message = f"RAG 侧车泄漏检查失败: {inspection_error}"
            if probe_error is not None:
                probe_error.add_note(message)
            else:
                raise SmokeFailure(message) from inspection_error
        else:
            if leaked:
                message = "RAG 侧车泄漏到测试独占的平台默认目录"
                if isinstance(probe_error, (SmokeFailure, SmokeCommandError)):
                    # main 只打印异常文本；仅保留异常链会丢失探针失败原因。
                    # 回归见 test_journal_probe_preserves_failure_with_leak。
                    raise SmokeFailure(f"{probe_error}; {message}") from probe_error
                if probe_error is not None:
                    probe_error.add_note(message)
                else:
                    raise SmokeFailure(message)
    marker = next((line for line in reversed(output.splitlines()) if line.startswith("JOURNAL-OK ")), None)
    if marker is None:
        raise SmokeFailure("RAG 侧车探针未输出标记")
    try:
        payload = json.loads(marker[len("JOURNAL-OK "):])
    except ValueError as error:
        raise SmokeFailure("RAG 侧车探针标记后的 JSON 非法") from error
    if Path(str(payload.get("default_root", ""))).resolve() != default_root.resolve():
        raise SmokeFailure("RAG 侧车子进程的平台默认根与独占目录不一致")
    identity = os.path.normcase(os.path.realpath(data_dir / "data" / "smoke.sqlite"))
    expected = data_dir / "rag" / hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16] / "pending.json"
    if Path(str(payload.get("path", ""))) != expected or payload.get("exists") is not True:
        raise SmokeFailure("RAG 侧车未落在注入的数据根目录")
    if payload.get("installed"):
        raise SmokeFailure("安装目录出现 RAG 侧车产物")
    log("安装态守卫通过：RAG 侧车隔离落盘，独占默认目录零泄漏")


def wait_ready(base: str, log_path: Path, timeout: float = 60.0, *, app: Any = None) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if http(f"{base}/", timeout=3)[0] == 200:
            return
        # 应用进程已死就没有再等的意义：立即失败并带上日志尾部
        if app is not None and app.proc is not None and app.proc.poll() is not None:
            break
        time.sleep(0.5)
    tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else "(无日志)"
    raise SmokeFailure(f"应用未在 {timeout:.0f}s 内就绪\n日志尾部:\n{tail}")


def assert_http_surface(base: str, port: int) -> None:
    status, body = http(f"{base}/")
    if status != 200 or "<!DOCTYPE" not in body.upper():
        raise SmokeFailure(f"首页异常: {status}")
    for path in ("/app.js", "/style.css", "/icons/bell.svg"):
        status, _ = http(base + path)
        if status != 200:
            raise SmokeFailure(f"静态资源 {path} 返回 {status}（wheel 里缺资源？）")
    status, _ = http(f"{base}/plugin-assets/calendar/ui.js")
    if status != 200:
        raise SmokeFailure(f"插件资源返回 {status}（插件前端未随包分发？）")
    status, body = http(f"{base}/settings")
    if status != 200 or "<!DOCTYPE" not in body.upper():
        raise SmokeFailure(f"SPA 回退异常: {status}")
    status, _ = http(f"{base}/no-such-file.js")
    if status != 404:
        raise SmokeFailure(f"未知带扩展名资源应 404，实际 {status}")
    log("HTTP 断言通过：首页/资源/插件资源/SPA 回退/未知 404")


def assert_writes(base: str, port: int, python: Path, env: dict[str, str], data_dir: Path, cache_dir: Path, settings_file: Path, tmp: Path) -> None:
    """真实写入：配置保存（HTTP）/ 用例导出（辅助进程）/ 基准 runner 与默认目录断言。"""
    origin = f"http://127.0.0.1:{port}"
    status, body = http(f"{base}/api/settings/env", method="PUT", payload={"items": {"LOG_LEVEL": "WARNING"}}, origin=origin)
    if status != 200:
        raise SmokeFailure(f"保存配置失败: {status} {body[:300]}")
    if not settings_file.exists() or "LOG_LEVEL=WARNING" not in settings_file.read_text(encoding="utf-8"):
        raise SmokeFailure(f"配置未写入 {settings_file}（写入隔离失效？）")
    log("写入步骤 1/5 通过：配置保存落在 BRIEFDESK_SETTINGS_FILE")

    export_code = (
        INSTALLED_GUARD
        + "import asyncio\n"
        "from briefdesk.plugins.benchmark import store\n"
        "case = {\"id\": \"smoke-1\", \"note\": \"smoke\", \"message\": {\"msg_id\": \"m1\", \"content\": \"smoke\"}, \"old_title\": \"t\", \"key_info\": \"\", \"expected\": {\"title\": \"smoke\"}}\n"
        "print(asyncio.run(store.export_fromweb(\"title\", [case])))\n"
    )
    out = run([str(python), "-c", export_code], env=env, timeout=300, cwd=tmp)
    exported = data_dir / "benchmark" / "cases" / "title.fromweb.json"
    if not exported.exists() or str(exported) not in out:
        raise SmokeFailure(f"用例导出未落在用户数据目录: {out.strip()}")
    log("写入步骤 2/5 通过：Web 导出写用户用例目录")

    cases_dir = run(
        [
            str(python), "-c",
            INSTALLED_GUARD + "from briefdesk.plugins.benchmark import store; print(store.PACKAGE_CASES_DIR)",
        ],
        env=env,
        timeout=120,
        cwd=tmp,
    ).strip()
    run_dir = tmp / "runner-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            str(python), "-m", "briefdesk.plugins.benchmark.runner",
            "--run-dir", str(run_dir),
            "--db", str(tmp / "runner-bench.sqlite"),
            "--cases-dir", cases_dir,
            "--source", "file",
            "--ai-provider", "stub",
            "--features", "dedup", "attach",
        ],
        env=env,
        timeout=600,
        # python -m 会把 cwd 放 sys.path 首位：cwd 必须是仓库外，否则跑的是源码树
        cwd=tmp,
    )
    if not (run_dir / "report.json").exists():
        raise SmokeFailure(f"基准 runner 未产出报告: {sorted(p.name for p in run_dir.iterdir())}")
    report_data = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    attach = (report_data.get("features") or {}).get("attach")
    if not attach or not attach.get("summary", {}).get("cases") or attach.get("summary", {}).get("error_cases") != 0:
        raise SmokeFailure("基准 runner 报告缺少非空且零错误的 attach 功能结果")

    # 3b) 安装态顺序会话流回放（stub）与 recorder 导出冒烟（验证包内证据哈希零 scripts 依赖）
    replay_fixture = tmp / "smoke-replay.json"
    replay_fixture.write_text(
        json.dumps(
            {
                "feature": "replay",
                "cases": [
                    {
                        "id": "smoke-rp-1",
                        "origin": "manual",
                        "source_kind": "synthetic",
                        "messages": [
                            {
                                "msg_id": "rm1",
                                "content": "校园摄影社招新，4月20日体育馆门口集合报名",
                                "sender_name": "张伟",
                                "sender_id": "u1",
                                "session_id": "s1",
                                "group_name": "招新群",
                                "timestamp": "2026-04-05 14:00",
                                "source": "bench",
                            }
                        ],
                        "expected_cards": [
                            {"category": "活动通知", "required_msg_ids": ["rm1"]}
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    replay_out = tmp / "replay-reports"
    run(
        [
            str(python), "-m", "briefdesk.plugins.benchmark.cli",
            "--replay", str(replay_fixture),
            "--ai-provider", "stub",
            "--out", str(replay_out),
        ],
        env=env,
        timeout=300,
        cwd=tmp,
    )
    replay_reports = list(replay_out.glob("replay-*.json"))
    if len(replay_reports) != 1:
        raise SmokeFailure("安装态 replay CLI 未产出报告 JSON")
    replay_summary = json.loads(replay_reports[0].read_text(encoding="utf-8"))["summary"]
    if any(replay_summary.get(key) != expected for key, expected in (
        ("cases", 1), ("expected_cards", 1), ("matched_cards", 1),
        ("error_cases", 0), ("noise_leak_count", 0),
    )):
        raise SmokeFailure(f"安装态 replay 未完成预期匹配或存在错误/噪声: {replay_summary}")

    rec_code = (
        INSTALLED_GUARD
        + "import asyncio\n"
        "from briefdesk.plugins.benchmark import recorder\n"
        "from briefdesk.types import BatchContext, ClassifyObservation, InternalMessage\n"
        "recorder.reset()\n"
        "recorder.set_enabled(True)\n"
        "m = InternalMessage(msg_id='rc1', content='校园活动通知', sender_name='甲', sender_id='u1', session_id='s1', group_name='测试群', timestamp=1770000000, source='bench')\n"
        "b = BatchContext(messages=[m], client=None, classify_checks=[ClassifyObservation(msg_index=0, outcome='include', category='活动通知')])\n"
        "recorder.record_batch(b)\n"
        "res = asyncio.run(recorder.export_recorded())\n"
        "assert res['counts']['classify'] == 1, res\n"
    )
    run([str(python), "-c", rec_code], env=env, timeout=180, cwd=tmp)
    log("写入步骤 3/5 通过：基准 runner（含 attach）、replay CLI 与 recorder 安装态冒烟通过")

    defaults = run(
        [
            str(python), "-c",
            INSTALLED_GUARD
            + "from briefdesk.plugins.benchmark import cli, supervisor; "
            "print(cli._out_dir_arg(None)); print(supervisor._runs_root())",
        ],
        env=env,
        timeout=120,
        cwd=tmp,
    ).splitlines()
    if Path(defaults[0]) != data_dir / "benchmark" / "reports":
        raise SmokeFailure(f"CLI 默认报告目录异常: {defaults[0]}")
    if Path(defaults[1]) != cache_dir / "benchmark" / "runs":
        raise SmokeFailure(f"supervisor 运行目录异常: {defaults[1]}")
    log("写入步骤 4/5 通过：CLI 报告目录与 supervisor 运行目录落用户目录")

    # 5) Web 基准运行（**故意失败**）：证明 supervisor 运行目录落缓存目录，且
    #    运行中失败也能收尾——清理契约里最容易被忽略的就是异常路径。
    #    终态必须按 **run_id + 终态记录** 判定，不用「running 字段缺席」：请求失败
    #    （非 200/连接拒绝）被当成「已收尾」时，应用中途崩掉也能通过本步骤。
    status, body = http(
        f"{base}/api/benchmark/run", method="POST", payload={"features": ["title"]}, origin=origin
    )
    if status != 200:
        raise SmokeFailure(f"启动基准失败: {status} {body[:300]}")
    try:
        started = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SmokeFailure(f"启动响应不是 JSON: {exc}") from exc
    if not isinstance(started, dict) or started.get("started") is not True:
        raise SmokeFailure(f"启动响应异常: {body[:300]}")
    run_id = started.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise SmokeFailure(f"启动响应缺 run_id: {body[:300]}")
    run_dir = wait_benchmark_terminal(base, run_id, cache_dir / "benchmark" / "runs", timeout=180)
    log(f"写入步骤 5/5 通过：基准运行目录 {run_dir.name}（终态已按 run_id 核对）")


def wait_benchmark_terminal(
    base: str,
    run_id: str,
    runs_root: Path,
    *,
    timeout: float,
    fetcher: Callable[..., tuple[int, str]] | None = None,
) -> Path:
    """按 run_id 轮询到运行终态；协议错误立即失败，临时故障在期限内重试。

    `running` 存在但非 bool（含 null）是协议失败，字段缺失按过渡态重试；判据
    （与 supervisor 的三态契约同源）：meta.json 存在、meta.run_id 一致、
    terminal.state ∈ {completed, failed-recorded, aborted}、terminal.exit_code 是
    实际整数（bool/None 不算）。exit_code 允许非零——本步骤验证的是「失败也能
    收尾」，不要求业务成功。meta 由 supervisor 在 spawn 前先写、终态后补写，
    中间态（缺文件/半写 JSON）按期限重试；只有期限耗尽才失败。期限在循环开头、
    响应返回后与接受终态前各核对一次，单次请求的 timeout 收敛到剩余预算——否则
    跨过期限后返回的合法终态仍会被接受。

    fetcher 缺省为 http（生产形态不变）；注入是为了让终态状态机的协议分支
    在 pytest 内可判定（回归见 tests/test_wheel_smoke_lifecycle.py）——真跑
    仍由 CI 的 wheel-smoke 覆盖，两者不可互替。
    """
    fetch = fetcher if fetcher is not None else http
    deadline = time.monotonic() + timeout

    def _deadline_passed() -> None:
        # 三处共用同一条失败消息（调用方按「按 run_id 核对的终态」断言）
        if time.monotonic() >= deadline:
            raise SmokeFailure(
                f"基准运行 {run_id} 未在 {timeout:.0f}s 内出现按 run_id 核对的终态（清理契约失效？）"
            )

    while True:
        _deadline_passed()
        # 单次请求不得超过剩余预算：固定 5s 会在期限将到时白等一轮，跨过期限后
        # 返回的响应还会被当作有效结果
        remaining = max(deadline - time.monotonic(), 0.1)
        status, body = fetch(f"{base}/api/benchmark/run", timeout=min(5, remaining))
        _deadline_passed()
        if status == 200:
            try:
                state = json.loads(body)
            except json.JSONDecodeError:
                state = None
            if not isinstance(state, dict):
                raise SmokeFailure(f"基准状态响应不是 JSON 对象: {body[:200]}")
            # 字段存在即必须有确定语义：None/字符串/数字说明响应形态已变，按过渡态
            # 继续等会把它拖成期限耗尽，把「契约被破坏」误报成「收尾慢」（回归见
            # tests/test_wheel_smoke_lifecycle.py 的非 bool 用例）
            if "running" in state and not isinstance(state["running"], bool):
                raise SmokeFailure(f"基准状态响应的 running 不是布尔值: {body[:200]}")
            if state.get("running") is False and state.get("run_id") == run_id:
                run_dir = _locate_run_dir(runs_root, run_id, deadline)
                if run_dir is not None:
                    _deadline_passed()  # 定位期间可能已跨过期限：合法终态也不接受
                    return run_dir
        elif status in (502, 503, 504):
            pass  # 应用临时不可达（收尾中的重启窗口）：期限内重试
        elif status != 0 and status < 500:
            raise SmokeFailure(f"基准状态请求失败: HTTP {status} {body[:200]}")
        time.sleep(1)


def _locate_run_dir(runs_root: Path, run_id: str, deadline: float) -> Path | None:
    """在 runs_root 里按 meta.run_id 找本次运行目录；未出现/未终态返回 None 继续等。

    不用「名字排序后的最新目录」：并发/重试产生的其他运行目录会被误认成本次。
    """
    if not runs_root.exists():
        return None
    for child in runs_root.iterdir():
        if not child.is_dir():
            continue
        meta_path = child / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue  # 半写/正在写：按期限重试
        if not isinstance(meta, dict) or meta.get("run_id") != run_id:
            continue
        terminal = meta.get("terminal")
        if not isinstance(terminal, dict):
            continue
        if terminal.get("state") not in ("completed", "failed-recorded", "aborted"):
            continue
        exit_code = terminal.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            continue  # 终态行有了但退出码没落盘：等下一次
        return child
    if time.monotonic() >= deadline:
        raise SmokeFailure(f"运行目录里找不到 {run_id} 的带终态记录（runs_root={runs_root}）")
    return None


def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    """递归指纹：相对路径 → (size, mtime_ns)。只 stat，不读内容，也不建目录。

    为什么不只比顶层条目：泄漏可能表现为**往已存在的运行目录里写文件**（开发机上本来
    就有历史运行记录），那时条目集合不变、只看名字会漏判。用 size + mtime_ns 与
    tests/test_db.py 的「旧库不变」断言同源（刻意不碰 atime：读操作会改它）。
    """
    if not root.exists():
        return {}
    fingerprint: dict[str, tuple[int, int]] = {}
    for path in root.rglob("*"):
        try:
            stat = path.stat()
        except OSError:
            continue  # 扫描期间被删除/不可访问：跳过而不是崩掉断言
        fingerprint[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return fingerprint


def assert_tree_unchanged(root: Path, before: dict[str, tuple[int, int]], *, why: str) -> None:
    """断言目录内容与快照一致（新增 / 删除 / 改动都算失败）。"""
    after = snapshot_tree(root)
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(key for key in set(before) & set(after) if before[key] != after[key])
    if added or removed or changed:
        raise SmokeFailure(
            f"{why}: {root}（本次新增 {added[:5]}，删除 {removed[:5]}，改动 {changed[:5]}）"
            "——若确有应用在同时运行基准，请关掉后重跑"
        )


def assert_no_leaks(
    venv: Path,
    data_dir: Path,
    cache_dir: Path,
    settings_file: Path,
    real_runs_root: Path,
    real_runs_before: dict[str, tuple[int, int]],
) -> None:
    """site-packages 不得新增库/配置/报告/别名注册表；真实用户缓存目录不得被本次冒烟改动。

    真实目录用**前后快照对比**而不是「必须不存在」：开发机上本来就有历史运行记录，
    存在性断言会在任何用过的机器上必然失败（CI 的干净 runner 掩盖了这一点）。快照
    对比在干净机器上等价于原断言，在已用过的机器上则能真正证明「本次没写进去」。
    """
    site_packages = next(venv.glob("Lib/site-packages"), None) or next(venv.glob("lib/python*/site-packages"), None)
    if site_packages is None:
        raise SmokeFailure("找不到 venv 的 site-packages")
    leaks = [
        str(path.relative_to(site_packages))
        for pattern in (
            "**/*.sqlite",
            "**/settings.env",
            "**/benchmark/runs/**",
            "**/pseudonym/**",
            "**/mapping.lock",
            "**/*.tmp",
        )
        for path in site_packages.glob(pattern)
    ]
    if leaks:
        raise SmokeFailure(f"site-packages 出现运行期产物: {leaks[:10]}")
    if not (data_dir / "data" / "briefdesk.sqlite").exists():
        raise SmokeFailure(f"默认库未落在 {data_dir}/data（DB_PATH 被继承？）")
    if not (data_dir / "pseudonym" / "mapping.json").exists():
        raise SmokeFailure(
            f"别名注册表未落在 {data_dir}/pseudonym（BRIEFDESK_DATA_DIR 被绕过？）"
        )
    if not settings_file.exists():
        raise SmokeFailure("临时 settings 文件未被写入")
    if not cache_dir.exists():
        raise SmokeFailure("临时缓存目录未被使用（基准运行目录没落这里？）")
    assert_tree_unchanged(
        real_runs_root,
        real_runs_before,
        why="真实用户缓存目录被本次冒烟写入（BRIEFDESK_CACHE_DIR 未生效？）",
    )
    log("隔离断言通过：site-packages 无产物、别名注册表落在注入目录、真实用户缓存目录与冒烟前一致")


def main() -> int:
    # 输出统一 UTF-8：Windows runner 的控制台默认是 ANSI 代码页（cp1252），
    # 直接 print 中文会抛 UnicodeEncodeError 让冒烟在第一步就失败；
    # errors=replace 保证即使流不可重配也不会因日志字符崩掉验收。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass  # 非可重配置流（测试捕获/已关闭）保持原样
    global _active_commands
    parser = argparse.ArgumentParser(
        description="wheel 冒烟：默认装本地构建的 wheel；--install-from testpypi / pypi 装索引上的"
        "发布物，配 --from-sdist 则强制源码分发包并在本地构建"
    )
    parser.add_argument("--install-from", choices=("local", "testpypi", "pypi"), default="local")
    parser.add_argument(
        "--from-sdist", action="store_true", help="从索引装源码分发包并本地构建（需 --install-from testpypi/pypi）"
    )
    parser.add_argument(
        "--version", default="", help="--install-from testpypi / pypi 时必填：断言装到的版本"
    )
    args = parser.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="briefdesk-smoke-"))
    data_dir = tmp / "data"
    cache_dir = tmp / "cache"
    settings_file = tmp / "settings.env"
    # 全部命令（构建/pip/应用/辅助探测）都在同一个所有权容器里：close_all 之后再做
    # 最终检查——进程没退干净时写的产物不算数，也没法宣称「无泄漏」。
    commands = SmokeCommands(tmp)
    _active_commands = commands
    # 最初异常为主错误：清理/泄漏错误用 add_note 追加诊断，不在 finally 里 return 吞掉
    primary_error: BaseException | None = None
    #: 正在向调用方传播的意外异常：没有转写成主错误，但同样属于失败路径（现场必须保留）
    unexpected_error: BaseException | None = None
    real_runs_before: dict[str, tuple[int, int]] | None = None
    cleanup_error: Exception | None = None
    try:
        if args.install_from in INDEXES:
            if not args.version:
                raise SmokeFailure(
                    f"--install-from {args.install_from} 需要 --version（例如 --version 0.1.0.dev1）"
                )
            venv = make_venv(tmp)
            python = venv_python(venv)
            install_from_index(
                python, args.version, index=args.install_from, from_sdist=args.from_sdist, cwd=tmp
            )
            assert_installed_resources(python, tmp)
        else:
            if args.from_sdist:
                raise SmokeFailure("--from-sdist 需要 --install-from testpypi 或 pypi：本地模式构建的就是 wheel")
            wheel = build_wheel(tmp)
            assert_manifest(wheel)
            venv = make_venv(tmp)
            install_wheel(venv, wheel)
            python = venv_python(venv)
        assert_vendor_importable(python, tmp)
        # 安装态守卫：别名注册表写到注入的数据目录、安装目录零泄漏。放在应用启动前，
        # 失败时报错指向「装坏的新模块 / 落点不对」，而不是后面的 wait_ready 超时。
        assert_pseudonym_isolation(python, tmp, data_dir)
        assert_journal_isolation(python, tmp, data_dir)
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = app_env(data_dir=data_dir, cache_dir=cache_dir, settings_file=settings_file, port=port)
        # 真实用户缓存目录：不注入 BRIEFDESK_* 时应用会去那里——冒烟全程必须不碰它。
        # 探针形态见 RUNTIME_DIR_PROBE（只导入 briefdesk.paths，纯路径计算）。
        probe_env = {key: value for key, value in os.environ.items() if key in ENV_ALLOWLIST}
        real_runs_root = Path(
            run(
                [str(python), "-c", RUNTIME_DIR_PROBE],
                env=probe_env,
                timeout=120,
                cwd=tmp,
            ).strip()
        )
        # 快照点在此处：之前的构建/建 venv/装包都不导入本包（briefdesk/__init__.py 为空），
        # 且本次探测只算路径、不建目录——从这里开始的写入都算泄漏
        real_runs_before = snapshot_tree(real_runs_root)
        log(f"真实用户缓存目录（本次不得改动，当前 {len(real_runs_before)} 个条目）: {real_runs_root}")
        workdir = tmp / "cwd"
        workdir.mkdir(parents=True, exist_ok=True)
        log(f"启动 console script（cwd={workdir}，端口 {port}）")
        app = commands.start_app([str(console_script(venv))], env=env, cwd=workdir)
        app_log = app.log_path  # 包装进程把应用输出写进命令目录的 output.log
        wait_ready(base, app_log, app=app)
        assert_http_surface(base, port)
        assert_writes(base, port, python, env, data_dir, cache_dir, settings_file, tmp)
        # 先确认全部所属进程退出，再做最终检查——进程没退干净时写的产物不算数，
        # 也没法宣称「真实目录与冒烟前一致」。
        try:
            commands.close_all(timeout=15)
        except SmokeCommandError as error:
            cleanup_error = error
        if real_runs_before is not None and cleanup_error is None:
            assert_no_leaks(venv, data_dir, cache_dir, settings_file, real_runs_root, real_runs_before)
        elif cleanup_error is not None:
            raise SmokeFailure(f"所属进程未全部确认退出，跳过最终检查并保留现场: {cleanup_error}")
        # 不在此处 return：try 内的返回会把「成功」压栈，finally 里置位的 primary_error
        # 再也改变不了它——收尾清理或现场删除失败会被静默报成通过（退出码 0）。
        # 「冒烟通过」文案与返回值统一由 try/finally 之后的出口按 primary_error 决定。
    except SmokeFailure as error:
        primary_error = error
    except SmokeCommandError as error:
        primary_error = SmokeFailure(f"命令管理失败: {error}")
        # 包装成 SmokeFailure 会丢掉原异常的 notes，而探针的补充诊断（例如泄漏检查失败）
        # 只写在 notes 里；不转抄的话 stderr 只剩命令管理失败一句。
        for note in getattr(error, "__notes__", []) or []:
            primary_error.add_note(note)
    except BaseException as error:  # 意外异常与中断按原类型继续传播
        # 脚本自身的 bug（ValueError/AttributeError/KeyError…）和 Ctrl-C 恰恰最
        # 需要现场的场合：置传播标记后原样 re-raise 保留 traceback 语义，现场路径
        # 在 finally 里、传播前打印。旧白名单只接三类异常并转写返回 1，其余类型
        # 照样走删除分支——报错让人查现场而现场已经没了。
        unexpected_error = error
        raise
    finally:
        try:
            commands.close_all(timeout=15)
        except Exception as close_error:  # noqa: BLE001 — 清理失败追加诊断，不吞主异常
            if primary_error is not None:
                primary_error.add_note(f"收尾清理也失败: {close_error}")
            elif unexpected_error is not None:
                unexpected_error.add_note(f"收尾清理也失败: {close_error}")
            else:
                # 成功路径上清理失败 = 不通过：转为失败并保留现场
                primary_error = SmokeFailure(f"冒烟收尾清理失败，不视为通过: {close_error}")
        _active_commands = None
        # 现场处置只看「是否有任何异常被记录或在传播」；删除现场要求两者皆无。
        if primary_error is not None:
            print(f"[wheel-smoke] 失败: {primary_error}", file=sys.stderr, flush=True)
            for note in getattr(primary_error, "__notes__", []) or []:
                print(f"[wheel-smoke]   {note}", file=sys.stderr, flush=True)
            print(f"[wheel-smoke] 现场保留在 {tmp}（含 venv 与日志，便于定位）", file=sys.stderr, flush=True)
        elif unexpected_error is not None:
            # 意外异常/中断：只补现场路径一行，失败详情交给随后打印的 traceback
            print(f"[wheel-smoke] 现场保留在 {tmp}（含 venv 与日志，便于定位）", file=sys.stderr, flush=True)
        else:
            try:
                shutil.rmtree(tmp)
            except OSError as remove_error:
                # 成功路径的现场清理也属于验收：删除失败视为不通过并说明残余目录
                print(
                    f"[wheel-smoke] 检查通过，但清理现场失败（残余目录）: {tmp}（{remove_error}）",
                    file=sys.stderr, flush=True,
                )
                primary_error = SmokeFailure(f"现场清理失败: {remove_error}")
            else:
                print(f"[wheel-smoke] 冒烟通过，现场已清理: {tmp}")
    # 结果在 try/finally 完整结束后统一返回：finally 里不 return（会吞异常）
    if primary_error is not None:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
