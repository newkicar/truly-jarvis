"""Goal 命令测试共享 harness：自建临时目录纪律（禁 tmp_path / tempfile.mkdtemp，
本机 pytest 基 temp 目录 WinError5 中毒先例）。

tests/ 下 goal 相关测试统一 `from tests._goal_harness import goal_tmp`。

#436: .env 发现链隔离——goal create 分支经无根回落（permission_state 缺省）走裸
load_config()，.env 候选序 = 项目根 → 安装根；无 .env 环境（新 worktree / 便携版 /
CI 无凭据面）两候选皆缺失 → KeyError「缺少必需配置项」整族假红（环境产物，非代码
回归）。goal_tmp 内把 src.config.resolve_env_file 指向自建假 .env（4 键假值），
无根回落语义保持（仍走裸 load_config()，仅 stub .env 端点）。
"""
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path

_GOAL_TEST_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "goal-cmd-test-tmp"

# #436: 假 .env——REQUIRED_ENV_KEYS 四键假值（goal 测试只断言命令文案，不触网不使用值；
# .invalid 为 RFC 2606 保留域，双保险）。
_FAKE_ENV_TEXT = (
    "BASE_URL=https://fake.invalid/v1\n"
    "API_KEY=sk-fake-goal-test\n"
    "MODEL_ID=fake-goal-model\n"
    "TAVILY_KEY=tvly-fake-goal-test\n"
)


@contextmanager
def goal_tmp(name: str):
    """os.makedirs 自建唯一目录（uuid8 后缀防并发撞名），用完 rmtree。

    隔离面（finally 按 prev 还原，防跨测试/跨文件泄漏）：
    - #72 JARVIS_HOME → d：load_config 读不到本机真实 ~/.jarvis/jarvis.json
      （本机 goals.max_turns: 0 会泄漏出 1/∞ 污染断言）；d 无 jarvis.json → 回落默认 200。
    - #436 src.config.resolve_env_file → d/fake-env/.env：无 .env 环境下 goal create
      分支裸 load_config() 不再 KeyError 假红。config.py 经 `from src.project_paths
      import resolve_env_file` 绑定，须 patch src.config 命名空间（patch
      src.project_paths 对已绑定名字无效；先例 test_mcps_env_interp /
      test_load_config_overrides 同族）。lambda 忽略 root 参恒返假文件（文件必存在
      → load_config 的安装根 .env 兜底分支不触发，install_root 无需 patch）。
    """
    d = _GOAL_TEST_BASE / f"{name}-{uuid.uuid4().hex[:8]}"
    os.makedirs(d, exist_ok=True)
    # #436: 自建假 .env（os.makedirs 纪律，禁 tempfile）
    env_dir = d / "fake-env"
    os.makedirs(env_dir, exist_ok=True)
    env_file = env_dir / ".env"
    env_file.write_text(_FAKE_ENV_TEXT, encoding="utf-8")

    prev = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(d)
    from src import config as _cfg

    prev_resolve = _cfg.resolve_env_file
    _cfg.resolve_env_file = lambda project_root=None: env_file
    try:
        yield d
    finally:
        _cfg.resolve_env_file = prev_resolve
        if prev is None:
            os.environ.pop("JARVIS_HOME", None)
        else:
            os.environ["JARVIS_HOME"] = prev
        shutil.rmtree(d, ignore_errors=True)
