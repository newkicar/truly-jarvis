"""配置加载。

读取 .env（BASE_URL/API_KEY/MODEL_ID/TAVILY_KEY）与 javis.json，产出配置 dataclass。
可变项均来自 javis.json，不写死。

注意：当前 .env 是 ':' 分隔、小写键的非标准格式（python-dotenv 读不了），
因此提供自定义解析：同时支持 'KEY:VALUE' 与 'KEY=VALUE'，键名大小写不敏感。
"""
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from src.project_paths import (
    CHECKPOINTS_DIR,
    discover_project_root,
    ensure_user_home,
    install_root,
    resolve_env_file,
    resolve_jarvis_json,
    resolve_user_jarvis_json,
    set_runtime_project_root,
)

REQUIRED_ENV_KEYS = ("BASE_URL", "API_KEY", "MODEL_ID", "TAVILY_KEY")

# 全局默认配置（~/.jarvis/jarvis.json）；仅非路径项，路径项由项目级 jarvis.json 决定
GLOBAL_DEFAULTS: dict = {
    "model": {
        "base_url_env": "BASE_URL",
        "api_key_env": "API_KEY",
        "model_id_env": "MODEL_ID",
        "image_input": "auto",
    },
    "mcps": {"servers": {}},
    "permissions": {
        "*": "ask",
        "execute": "ask",
        "write_file": "ask",
        "edit_file": "ask",
        "delete": "ask",
        # #378: 审批卡等待超时（秒）——超时自动拒绝并通知；≤0 = 禁用超时
        "approval_timeout_seconds": 600,
    },
    "hooks": {"permission": []},
    "rag": {
        "ollama_base_url": "http://localhost:11434",
        "embed_model": "quentinz/bge-small-zh-v1.5",
    },
    "execution": {
        "max_steps": 200,
        "auto_compact_on_overflow": True,
        "auto_compact_max_attempts": 1,
        "checkpoint_keep": 50,
        "tool_result_limit_kb": 64,
        "read_file_block_above_mb": 10,
        "checkpoint_warn_gb": 1,
        "edit_feedback": True,
        "edit_feedback_max": 10,
    },
    "goals": {"max_turns": 200, "complete_audit": True},
    # #364: 后台子代理并发上限（按主会话计在途任务数；task 工具 background=true）
    "subagent": {"max_background": 2},
    "tui": {"copy_on_select": True},
    "share_agent_skills": True,
    # #160: GUI MCP 注入开关（双击 exe 开箱可用：缺省 True，配了 servers 即生效）
    "mcp_enabled": True,
}

# #18: 裁决层（proxy.review，LLM 替我审批）缺省配置。
# 注意与 ADR-0014 的 proxy_threads 确定性「替我审批」是两回事：
# proxy_threads 是确定性转发，本段是 LLM 裁决层（#19 起消费，#18 仅装配注入）。
# #121 P3 起缺省 enabled=True（/proxy on 默认开裁决）；proxy 总开关关闭时门三条件
# 不满足，裁决层零行为变化不变量仍成立。
PROXY_REVIEW_DEFAULTS: dict = {
    "enabled": True,
    "script_aware": True,
    "model": "",
    "timeout_s": 30,
    "retries": 3,
    "reasoning_blind": True,
    "context_aware": False,
    "policy_extra": "",
    "breaker": {"deny_streak": 3, "deny_in_window": 10, "window": 50},
    "audit_log": "~/.jarvis/logs/proxy-review.jsonl",
    # #176/#244: LLM 判定层接入文件工具（write_file/edit_file/delete），
    # 缺省开（/proxy 核心体验）：文件工具先走零模型 floor（vault/区外/递归删除/
    # 编辑体量/超大写），其余交 LLM 裁决；失败关闭 = 回落人工审批（ask），绝不 deny。
    # 显式关闭：proxy.review.file_tools=false。
    "file_tools": True,
    # #176: 按工具的受信路径区（token 解析见 src/proxy_decide.resolve_trusted_roots）；
    # 区外路径命中 floor → 直接人工审批（零模型调用）。
    "file_trusted_roots": {
        "write_file": ["project_root", "%TEMP%", "~/.jarvis"],
        "edit_file": ["project_root", "%TEMP%", "~/.jarvis"],
        "delete": ["%TEMP%", "project_root"],
    },
}


def _clean_trusted_roots_list(val: object) -> list[str] | None:
    """#176: 校验受信路径区列表（file_trusted_roots 的每个工具一项）。

    接受非空字符串列表 → 返回 strip 后去掉空串的列表；
    形状不符（非 list / 含非 str / 清理后为空）→ 返回 None（调用方保留缺省）。
    """
    if not isinstance(val, list) or not all(isinstance(r, str) for r in val):
        return None
    cleaned = [r.strip() for r in val if r.strip()]
    return cleaned or None


def resolve_proxy_review(raw: object) -> dict:
    """解析 jarvis.json 的 proxy.review 段为完整 dict（#18）。

    - 非 dict / None → 返回全部缺省值的深拷贝（不别名 PROXY_REVIEW_DEFAULTS）；
    - dict → 逐键覆盖、缺键补默认、未知键保留；
    - breaker 两侧均为 dict 时做 dict 级合并（raw 覆盖缺省），否则整值取 raw；
    - #176: file_trusted_roots 两侧均为 dict 时按工具合并——每工具值须是
      非空字符串列表（strip 后去掉空串），合格工具覆盖缺省、不合格工具
      保留缺省；非 dict 的 raw 整键保留缺省。
    纯函数：不修改入参，返回值每次都是新 dict。
    """
    resolved = json.loads(json.dumps(PROXY_REVIEW_DEFAULTS))
    if not isinstance(raw, dict):
        return resolved
    for key, val in raw.items():
        if key == "breaker" and isinstance(val, dict):
            base_breaker = resolved.get("breaker")
            if isinstance(base_breaker, dict):
                merged = dict(base_breaker)
                merged.update(val)
                resolved["breaker"] = merged
                continue
        if key == "file_trusted_roots" and isinstance(val, dict):
            base = resolved.get("file_trusted_roots")
            if isinstance(base, dict):
                merged_roots = json.loads(json.dumps(base))
                for tool, roots in val.items():
                    cleaned = _clean_trusted_roots_list(roots)
                    if cleaned is not None:
                        merged_roots[tool] = cleaned
                resolved["file_trusted_roots"] = merged_roots
                continue
        resolved[key] = val
    return resolved

# #121 P2: execution-trust tier policy table defaults (jarvis.json proxy.tiers).
# T0 (readonly) has no key - readonly commands always fall back to ask;
# T1-T3 default review, T4 default deny.
PROXY_TIERS_DEFAULTS: dict = {
    "T1": "review",
    "T2": "review",
    "T3": "review",
    "T4": "deny",
}


def resolve_proxy_tiers(raw: object) -> dict:
    """#121 P2: jarvis.json proxy.tiers -> full tier policy table (pure fn).

    - non-dict/None -> deep copy of PROXY_TIERS_DEFAULTS;
    - dict -> known keys T1-T4 accept str values only (non-str keeps the
      default); unknown keys are preserved verbatim.
    """
    resolved = json.loads(json.dumps(PROXY_TIERS_DEFAULTS))
    if not isinstance(raw, dict):
        return resolved
    for key, val in raw.items():
        if key in resolved:
            if isinstance(val, str):
                resolved[key] = val
        else:
            resolved[key] = val
    return resolved


# #126 P4b: hard-sandbox defaults (jarvis.json top-level "sandbox" key;
# resolved by resolve_sandbox_config; defaults = hard=True +
# write_roots project/temp + network_default_off=True; the T3->allow
# single-knob is honored only when hard-sandbox caps are active).
SANDBOX_DEFAULTS: dict = {
    "hard": True,
    "write_roots": ["project", "temp"],
    "network_default_off": True,
    "network_whitelist": [],
}


def resolve_model_small(raw: object) -> dict:
    """解析 jarvis.json model.small 段（#363: 杂务小模型，纯函数）。

    杂务 = 压缩摘要 / GUI 会话命名 / 梦境沉淀 / /compact。语义：
    - 未配置（None）→ {}（缺省合法、不告警；杂务照走主模型）；
    - 非 dict → warning + {}（坏值不阻断启动）；
    - 对象形式 {"model_id": str, "temperature": float|None, "reasoning_effort": str}；
      model_id 缺失/空白 → warning + {}；
    - temperature 同 #344 语义（bool 排除、非数值 → None = 不传该参数，
      数字字符串宽容、int 归一 float）；
    - reasoning_effort low|medium|high（大小写不敏感），缺省 low（杂务不需要深推理）；
      非法值回落 low + warning。
    返回完整 dict（三键齐），不修改入参。
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logging.warning("model.small 必须为对象(dict)，忽略该段: %r", raw)
        return {}
    small_id = str(raw.get("model_id") or "").strip()
    if not small_id:
        logging.warning("model.small 缺少 model_id，忽略该段（杂务走主模型）: %r", raw)
        return {}
    temperature = raw.get("temperature")
    if temperature is not None:
        if isinstance(temperature, bool):
            logging.warning("model.small.temperature 为布尔，回落缺省不传该参数: %r", temperature)
            temperature = None
        else:
            try:
                temperature = float(temperature)
            except (TypeError, ValueError):
                logging.warning("model.small.temperature 非数值，回落缺省不传该参数: %r", temperature)
                temperature = None
    effort = raw.get("reasoning_effort", "low")
    if not isinstance(effort, str) or effort.strip().lower() not in ("low", "medium", "high"):
        logging.warning("model.small.reasoning_effort 非法，回落默认 low: %r", effort)
        effort = "low"
    else:
        effort = effort.strip().lower()
    return {"model_id": small_id, "temperature": temperature, "reasoning_effort": effort}


def resolve_sandbox_config(raw: object) -> dict:
    """#126 P4b: jarvis.json sandbox -> full hard-sandbox config (pure fn).

    - non-dict/None -> deep copy of SANDBOX_DEFAULTS;
    - dict -> "hard"/"network_default_off" accept bool only;
      "write_roots"/"network_whitelist" accept lists of str only
      (non-compliant values keep the default); unknown keys verbatim.
    """
    resolved = json.loads(json.dumps(SANDBOX_DEFAULTS))
    if not isinstance(raw, dict):
        return resolved
    for key, val in raw.items():
        if key in ("hard", "network_default_off"):
            if isinstance(val, bool):
                resolved[key] = val
        elif key in ("write_roots", "network_whitelist"):
            if isinstance(val, (list, tuple)) and all(isinstance(x, str) for x in val):
                resolved[key] = list(val)
        else:
            resolved[key] = val
    return resolved


def _deep_merge(base: dict, override: dict) -> dict:
    """合并两个 dict：override 覆盖 base（同 key），嵌套 dict 递归合并。"""
    merged = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，重配 stdout/stderr 为 UTF-8 以正确输出中文/emoji。"""
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass


@dataclass(frozen=True)
class Config:
    """JARVIS 运行时配置。"""

    project_root: Path
    base_url: str
    api_key: str
    model_id: str
    tavily_key: str
    vault_path: Path | None
    memory_dir: Path
    checkpoint_db: Path
    schedules_dir: Path
    skills: tuple[Path, ...]
    mcps: dict[str, object]
    permissions: dict[str, object]
    hooks: dict[str, object]
    agents: dict[str, object]
    rag_ollama_base_url: str
    rag_embed_model: str
    execution_max_steps: int
    tui: dict[str, object]
    # #135: jarvis.json 顶层 plugins 段（per-plugin enabled / path 覆盖；config > manifest；
    # 未知键保留不 fail，消费端 src.plugins 逐条 fail-soft 解析）；缺省 {} = 零 diff
    plugins: dict = field(default_factory=dict)
    # #03: 模型图片输入能力门（auto/on/off，缺省 auto：首发多模态，被拒后路径引用重试一次）。
    model_image_input: str = "auto"
    # #343: reasoning 回传开关（jarvis.json model.reasoning_passthrough，缺省 True：
    # 历史 AIMessage 的 additional_kwargs["reasoning_content"] 写回下轮请求；
    # false = 不支持该字段的网关逃生门，只关回传、不关捕获）
    reasoning_passthrough: bool = True
    # #344: 采样温度（jarvis.json model.temperature，float 可选）——缺省 None = 不传该参数
    # （网关/模型用自己的默认；此前写死 0，恢复旧行为配 "temperature": 0）
    temperature: float | None = None
    # #344: 推理档位（jarvis.json model.reasoning_effort，low|medium|high，缺省 "high"：
    # 编码/干活场景优先想清楚；非法值解析期回落 high + warning。网关对该参数 400 时
    # JarvisChatOpenAI 去掉参数重试一次，见 src/model_client.py）
    reasoning_effort: str = "high"
    # #363: 杂务小模型（jarvis.json model.small 段，对象形式 {model_id, temperature?,
    # reasoning_effort?}，resolve_model_small 解析）。缺省未配置 = {} → 压缩摘要/会话命名/
    # 梦境沉淀//compact 等杂务全走主模型（零行为变化）；配置后杂务优先小模型，
    # 调用失败自动回落主模型并日志留痕，绝不阻塞主流程。
    model_small: dict = field(default_factory=dict)
    # #364: 后台子代理并发上限（jarvis.json subagent.max_background，缺省 2：
    # task 工具 background=true 按主会话计在途任务数，超限返回可行动错误；
    # 钳 [0, 50]，0 = 禁用后台任务）
    subagent_max_background: int = 2
    # tui-ux15: 梦境沉淀（dream 段：enabled/cron，缺省 enabled=True、cron='0 3 * * *'）
    dream: dict[str, object] = field(default_factory=dict)
    # gui15 G2: 自动压缩上下文阈值（token）；>0 时启用 LangChain SummarizationMiddleware
    auto_compaction: int = 0
    # gui 任务完成三通道通知配置（notifications 段：sound/voice/email/email_cfg，缺省 sound=True 其余关闭；#81 扩展 completionSoundPath/fallbackSoundPath 两 wav 路径 + playCount 播放次数（缺省 ""/""/1，夹取 0-10））
    notifications: dict = field(default_factory=dict)
    # dotdir: LLM 模型上下文上限（token）；>0 时 deepagents 自带压缩按 fraction 触发（0.85/0.10），0=不启用
    context_limit: int = 0
    # #109: /usage 成本行——pricing（per-model 或 flat {"input","output"} 每 1M token 价）；空 = 不显示成本行
    pricing: dict = field(default_factory=dict)
    # dotdir keep-first: 压缩时开头逐字保留进 summary 的消息条数（0 = 不钉头，纯上游行为）；默认 0
    keep_first_messages: int = 0
    # #360: 压缩时最近逐字保留的消息条数（jarvis.json compaction.keep_recent，默认 6；
    # 与钉头 keep_first 并存；工具调用/结果成对不拆由上游 _find_safe_cutoff_point 保证）
    compaction_keep_recent: int = 6
    # goal: /goal 自动续跑预算（回合数）；jarvis.json goals.max_turns，缺省 200（0=不限）
    goals_max_turns: int = 200
    # #24: /goal token 预算；jarvis.json goals.token_budget，缺省 None=不限（0=不限档）
    goals_token_budget: int | None = None
    # #402: 完成审计独立化；jarvis.json goals.complete_audit，缺省 True = complete 前
    # verify 子代理逐条核对（两段式）；False = 旧行为（证据非空即 complete）
    goals_complete_audit: bool = True
    # #404: 连续无进度汇报索取阈值；jarvis.json goals.progress_every_turns，缺省 10
    # （0=从不索取；与 goals.PROGRESS_EVERY_TURNS_DEFAULT 同源，test_goals 漂移守卫钉测）
    goals_progress_every_turns: int = 10
    # #406: 无进展检测阈值；jarvis.json goals.no_progress_repeat / goals.no_change_turns，
    # 缺省 4 / 8（0=对应检测禁用；与 goals.NO_PROGRESS_REPEAT_DEFAULT /
    # NO_CHANGE_TURNS_DEFAULT 同源，test_goals 漂移守卫钉测）
    goals_no_progress_repeat: int = 4
    goals_no_change_turns: int = 8
    # #379: 合并队列（jarvis.json merge_queue 段）。红线：mq_auto 缺省 False =
    # 每次实际合并前弹卡人工确认；auto=True 仅限 verify PASS + CI 全绿 + 无冲突，
    # 且档位只能用户显式写 jarvis.json 开启（工具面不暴露 auto 参数，模型开不了）。
    mq_auto: bool = False
    mq_merge_method: str = "squash"  # squash | rebase | merge（缺省 squash+删分支）
    mq_skip_independent: bool = False  # 失败跳过独立 PR 继续；缺省 False = 暂停全部
    mq_verify_main_cmd: str = "python scripts/check.py --fast"  # 合并后验证 main（"" = 跳过）
    mq_poll_interval: float = 30.0  # ci_wait 轮询起步间隔（秒）
    mq_poll_max_interval: float = 120.0  # ci_wait 轮询退避封顶（秒）
    mq_ci_timeout: float = 3600.0  # ci_wait / 队列 CI 等待默认超时（秒）
    # issue-12: ~/.agents/skills 共享 skill 层开关（默认 True；非布尔值回落 True 并告警）
    share_agent_skills: bool = True
    # #160: GUI MCP 注入开关（jarvis.json 顶层 mcp_enabled，项目级；缺省 True，切项目自动重解析）
    mcp_enabled: bool = True
    # #18: 裁决层（proxy.review）完整配置 dict（缺键已由 resolve_proxy_review 补齐），
    # 注入共享 permission state 供 #19 LLM 裁决 middleware 消费；缺省 = PROXY_REVIEW_DEFAULTS 深拷贝
    proxy_review: dict = field(default_factory=dict)
    # #52: 三档判定层用户规则（jarvis.json proxy.safe_rules / proxy.danger_rules，fnmatch 原样透传）
    # 缺省 None = 仅用 #53 内置两表；非 None 原样传给 judge_command（_normalize_rules 归一）
    proxy_safe_rules: object = None
    proxy_danger_rules: object = None
    # #121 P2: execution-trust tier policy table (jarvis.json proxy.tiers,
    # resolved by resolve_proxy_tiers; defaults T1-T3 review / T4 deny;
    # injected into the shared permission state; P4b will honor "allow",
    # P2 only honors "deny")
    proxy_tiers: dict = field(default_factory=dict)
    # #149 工单 01: 代理决策核心（jarvis.json proxy.floor_patterns 原样透传，
    # None = 5 种子族；proxy.neutral_as 归一 n/s/s-no-structural，缺省 n = 现状不变）
    proxy_floor_patterns: object = None
    proxy_neutral_as: str = "n"
    # #126 P4b: 硬沙箱配置（jarvis.json 顶层 sandbox 键，resolve_sandbox_config 解析；
    # 缺省 hard=True + write_roots project/temp + network_default_off=True）
    sandbox: dict = field(default_factory=dict)
    # #32: 上下文超限反应层（execution.auto_compact_on_overflow / auto_compact_max_attempts）
    # 主代理回合捕获 context_overflow 时自动 /compact 并重放用户输入；缺省开、单回合至多 1 次（0=关闭）
    execution_auto_compact_on_overflow: bool = True
    execution_auto_compact_max_attempts: int = 1
    # #143: checkpoint 保留策略（execution.checkpoint_keep；GC 按线程保留最近 N 个边界点，缺省 50）
    execution_checkpoint_keep: int = 50
    # #361: 回合边界自动快照（jarvis.json snapshot.auto，缺省 True；False = /undo 回落消息层撤回）
    snapshot_auto: bool = True
    # #111: /model 模型候选表（jarvis.json models 段；条目 {name, reasoning?}；缺省空 = 现状零变化）
    models: list = field(default_factory=list)
    # #144 P0 护栏套件模块 A：工具结果护栏（jarvis.json execution 段；ToolResultGuardMiddleware L1/L2 阈值）
    # #348：缺省 256→64（显式配 256 的旧配置不受影响；截断前全文落盘 .jarvis/tool-output/）
    execution_tool_result_limit_kb: int = 64
    execution_read_file_block_above_mb: int = 10
    # #144 P0 护栏套件模块 D：checkpoint 库高水位报警阈值（GB；finalize_turn 每步只读 stat + /doctor 展示；只报警不 GC）
    execution_checkpoint_warn_gb: int = 1
    # #357: 编辑后自动格式化 + 单文件检查反馈（jarvis.json execution 段；
    # edit_file/write_file 成功结果尾附「[自动检查]」小节）；off = 不挂中间件 = 行为与现状一致
    execution_edit_feedback: bool = True
    execution_edit_feedback_max: int = 10
    # #345 第二步：memory 注入模式（jarvis.json memory.inject）——index=缺省只常驻索引
    # （全文由模型 read_file /memories/ 按需读）；full=逃生门恢复旧行为（deepagents
    # memory= 全文常驻注入）
    memory_inject: str = "index"
    # #345 第三步：指令文件（AGENTS.md）单文件体积护栏 KB（jarvis.json instructions.max_kb）；
    # 超限截断注入 + 显式标记 + 启动告警（文件本身不改）
    instructions_max_kb: int = 32
    # #359：嵌套 AGENTS.md 按需注入（jarvis.json instructions.nested，缺省开）——
    # 文件工具触及项目文件时注入其目录链指令；off = 不挂中间件 = 行为与现状一致
    instructions_nested: bool = True
    # #346: 工作模式（jarvis.json 顶层 mode：assistant 缺省 / coding 编码模式——
    # 短提示词 + 工具裁剪 + explore/general 子代理）；/mode 运行时切换不写盘
    mode: str = "assistant"
    # #358: 模型家族档案用户覆盖（jarvis.json model.profiles；同名覆盖内置、
    # 新名新增；条目 {match, prompt_suffix, tool_description_overrides, defaults}，
    # 解析与合并见 src/model_profiles.build_registry）；缺省 {} = 纯内置表
    model_profiles: dict = field(default_factory=dict)


def parse_env_text(text: str) -> dict[str, str]:
    """解析 .env 文本，支持 'KEY:VALUE' 与 'KEY=VALUE'，键名统一大写。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        first = min(
            (i for i in (line.find(":"), line.find("=")) if i != -1),
            default=-1,
        )
        if first == -1:
            continue
        key = line[:first].strip().upper()
        value = line[first + 1 :].strip()
        if key:
            result[key] = value
    return result


def parse_env_file(env_file: Path) -> dict[str, str]:
    """从文件读取并解析 .env。"""
    return parse_env_text(env_file.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- env 行级工具（tui-ux27：首启 .env 自动引导 + GUI 向导共用内核）


def _env_line_key(line: str) -> str | None:
    """env 行首键（与 parse_env_text 同一算法：首个 = / : 分隔符之前、strip、大写化）。

    注释行 / 空行 / 无分隔符行 → None。行级判定（防 API_KEY 与 SOK_API_KEY 子串互串）。
    """
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    first = min((i for i in (s.find(":"), s.find("=")) if i != -1), default=-1)
    if first == -1:
        return None
    return s[:first].strip().upper() or None


def upsert_env_file(
    target: Path,
    values: dict[str, str],
    *,
    header: str | None = None,
    ensure_keys: tuple[str, ...] = (),
) -> Path:
    """原子 upsert .env：既有行按 _env_line_key 原地重写 values 键（= / : 分隔都认）；其余行原样保留。

    - values 中文件未出现过的键尾插 `KEY=value`；
    - ensure_keys 中既不在文件也不在 values 的键尾插 `KEY=`（空值合法，
      load_config 缺键判定按「键不存在」，空串不算缺）；
    - 新文件（原无内容）且给 header → 首行插注释；
    - 原子写：tmp → replace；OSError 原样抛出（吞不吞由调用方定，如 GUI best-effort 兜底）。
    """
    lines: list[str] = []
    if target.is_file():
        lines = target.read_text(encoding="utf-8").splitlines()

    new_lines: list[str] = []
    written: set[str] = set()
    for raw in lines:
        key = _env_line_key(raw)
        if key in values:
            new_lines.append(f"{key}={values[key]}")
            written.add(key)
        else:
            new_lines.append(raw)

    if not lines and header:
        new_lines.insert(0, header)
    for key, value in values.items():
        if key not in written:
            new_lines.append(f"{key}={value}")
    present = {_env_line_key(ln) for ln in new_lines}
    for key in ensure_keys:
        if key not in present:
            new_lines.append(f"{key}=")
            present.add(key)

    text = "\n".join(new_lines)
    if new_lines:
        text += "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return target


class ConfigError(RuntimeError):
    """配置加载失败（如项目 jarvis.json 损坏）——带可操作的修复指引。

    #227：结构化字段 file/kind/line/column 供启动诊断（src.config_report）只读结构化信息
    渲染简明块（不回显 JSONDecodeError.doc / 文件内容片段）；str(exc) 仍为原消息措辞，
    既有 tests/test_config.py 断言保持绿。
    """

    def __init__(self, message, *, file=None, kind=None, line=None, column=None):
        super().__init__(message)
        self.file = file
        self.kind = kind
        self.line = line
        self.column = column


def _load_json_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_config(  # noqa: C901
    env_file: Path | None = None,
    json_file: Path | None = None,
    project_root: Path | None = None,
    *,
    env_overrides: dict[str, str] | None = None,
    sync_runtime: bool = True,
) -> Config:
    """加载 .env + jarvis.json，产出 Config。

    配置合并：~/.jarvis/jarvis.json（全局默认）+ 项目 jarvis.json（覆盖全局）。
    未显式传入路径时：从 cwd 发现 project_root，再解析 jarvis.json / .env。

    env_overrides（GUI 自配层）：必填键可由调用方直接提供（key 大小写不敏感），
    覆盖 .env 同名字段；.env 文件缺失不再抛 FileNotFoundError（= 无项目 .env，
    必需键全靠 overrides 或默认环境），仍缺键时 KeyError 提示。

    sync_runtime=False（#427）：纯读——跳过末尾 set_runtime_project_root 写回，
    进程全局项目根保持不变。供命令层会话绑定读取（GUI 多项目下裸读会把全局根
    踩成 cwd 发现目录、并读错项目的 jarvis.json/.env）；ensure_user_home() 不受
    影响（全局用户目录，非项目态）。缺省 True = 旧行为逐字节不变。
    """
    root = Path(project_root).resolve() if project_root else discover_project_root()
    if json_file is None:
        json_file = resolve_jarvis_json(root)
        if json_file.is_file():
            root = json_file.parent.resolve()
    else:
        json_file = Path(json_file).resolve()
        root = json_file.parent.resolve()

    if env_file is None:
        env_file = resolve_env_file(root)
    else:
        env_file = Path(env_file).resolve()

    if not env_file.is_file():
        fallback = install_root() / ".env"
        if fallback.is_file():
            env_file = fallback

    env = parse_env_file(env_file) if env_file.is_file() else {}
    if env_overrides:
        env = {**env, **{str(k).upper(): str(v) for k, v in env_overrides.items()}}

    missing = [k for k in REQUIRED_ENV_KEYS if k not in env]
    if missing:
        raise KeyError(
            f"缺少必需配置项（.env 或 env_overrides）: {', '.join(missing)}。"
            "请将 .env 放到项目根目录或安装目录；GUI 版完成首启向导"
            "（保存 LLM 配置时）会自动生成安装目录 .env。"
        )

    if json_file.is_file():
        try:
            data = _load_json_file(json_file)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # #227：结构化字段 kind="json-parse" + 行列取自 JSONDecodeError（lineno/colno）；
            # str(JSONDecodeError) 仅含 msg/line/col（不含 doc 全文），诊断输出安全；
            # UnicodeDecodeError 无行列 → None。消息措辞不变。
            raise ConfigError(
                "项目 jarvis.json 解析失败：" + str(json_file) + " 原因：" + str(exc) + " 解决：修正该文件 JSON 语法，或删除 " + str(json_file) + " 以回落全局配置。",
                file=json_file,
                kind="json-parse",
                line=getattr(exc, "lineno", None),
                column=getattr(exc, "colno", None),
            ) from exc
        if not isinstance(data, dict):
            # #227：结构化字段 kind="not-dict" + 文件路径；顶层类型名已在消息「当前 X」中（措辞不变）。
            raise ConfigError(
                "项目 jarvis.json 顶层必须为对象(dict)，当前 " + type(data).__name__ + "：" + str(json_file) + " 解决：修正为合法 JSON 对象，或删除该文件。",
                file=json_file,
                kind="not-dict",
            )
    else:
        data = {}
        logging.warning("项目 jarvis.json 不存在，回落全局配置+内置默认: %s", json_file)

    # 全局配置合并（项目覆盖全局，同 opencode 语义）
    global_cfg_path = resolve_user_jarvis_json()
    if global_cfg_path.is_file():
        try:
            global_data = _load_json_file(global_cfg_path)
            data = _deep_merge(global_data, data)
        except Exception as exc:
            logging.warning("全局配置 %s 解析失败，忽略: %s", global_cfg_path, exc)
    model_cfg = data.get("model", {})

    def _resolve_env_name(cfg_key: str, default: str) -> str:
        return model_cfg.get(cfg_key, default)

    base_url = env[_resolve_env_name("base_url_env", "BASE_URL")]
    api_key = env[_resolve_env_name("api_key_env", "API_KEY")]
    model_id = env[_resolve_env_name("model_id_env", "MODEL_ID")]
    tavily_key = env[_resolve_env_name("tavily_key_env", "TAVILY_KEY")]

    # #343: model.reasoning_passthrough 缺省 True；非布尔 fail-soft 回落 True 并告警
    # （同 share_agent_skills 容错写法；坏值不阻断启动）
    reasoning_passthrough = model_cfg.get("reasoning_passthrough", True)
    if not isinstance(reasoning_passthrough, bool):
        logging.warning(
            "model.reasoning_passthrough 非布尔，回落默认 True: %r", reasoning_passthrough
        )
        reasoning_passthrough = True

    # #344: model.temperature 可选 float——缺省/坏值 None = 不传该参数（网关/模型默认；
    # 不再写死 0）。bool 显式排除（isinstance(True, int) 为真的 Python 陷阱）
    temperature = model_cfg.get("temperature")
    if temperature is not None:
        if isinstance(temperature, bool):
            logging.warning("model.temperature 为布尔，回落缺省不传该参数: %r", temperature)
            temperature = None
        else:
            try:
                temperature = float(temperature)
            except (TypeError, ValueError):
                logging.warning("model.temperature 非数值，回落缺省不传该参数: %r", temperature)
                temperature = None

    # #344: model.reasoning_effort low|medium|high，缺省 high（干活场景优先想清楚）；
    # 大小写不敏感（strip + lower 归一）；非字符串/值域外回落 high + warning
    # （值域与 model_switch._VALID_TIERS 同步）
    reasoning_effort = model_cfg.get("reasoning_effort", "high")
    if not isinstance(reasoning_effort, str) or reasoning_effort.strip().lower() not in (
        "low",
        "medium",
        "high",
    ):
        logging.warning("model.reasoning_effort 非法，回落默认 high: %r", reasoning_effort)
        reasoning_effort = "high"
    else:
        reasoning_effort = reasoning_effort.strip().lower()

    # #358: model.profiles 用户档案覆盖（同名覆盖内置、新名新增；条目结构
    # 校验与合并统一在 src/model_profiles.build_registry fail-soft，此处只做
    # 非对象 fail-soft + 原样透传——非法条目在 registry 构建期告警丢弃）
    model_profiles_raw = model_cfg.get("profiles", {})
    if not isinstance(model_profiles_raw, dict):
        logging.warning("model.profiles 应为对象，回落空配置: %r", model_profiles_raw)
        model_profiles_raw = {}

    # #363: model.small 杂务小模型段——未配置/坏值 → {}（杂务照走主模型）；
    # 解析与告警全在 resolve_model_small 内完成，此处不抛异常
    model_small = resolve_model_small(model_cfg.get("small"))

    # 知识库（可选）：javis.json `knowledge_base` 优先，兼容旧键 `obsidian_vault`；
    # 空字符串 / null / 两键均缺省 → None（本次会话没有 /vault/）。
    kb_raw = data.get("knowledge_base", data.get("obsidian_vault"))
    vault = Path(os.path.expandvars(str(kb_raw))).resolve() if kb_raw else None
    # dotdir: memory_dir 缺省/哨兵值（旧模板默认 "memory"、空串，均视为未设置）→ 项目级 .jarvis/memory
    # 全局 ~/.jarvis/memory 仅作 copy-seed 播种源（memory_dir.maybe_migrate_memory 一次性拷贝，全局目录不动）
    # 其他显式值：相对 → 以项目根解析；绝对 → 原样（显式值语义不变）
    _mem_raw = data.get("memory_dir", "memory")
    if _mem_raw in ("memory", "", None):
        memory = (root / ".jarvis" / "memory").resolve()
    else:
        _mem_p = Path(os.path.expandvars(str(_mem_raw)))
        memory = _mem_p.resolve() if _mem_p.is_absolute() else (root / _mem_p).resolve()
    checkpoint_db = (root / CHECKPOINTS_DIR / "checkpoints.sqlite").resolve()
    schedules_dir = (root / data.get("schedules_dir", "schedules")).resolve()
    skills = tuple((root / s).resolve() for s in data.get("skills", []))
    mcps = data.get("mcps", {})
    if not isinstance(mcps, dict):
        mcps = {}

    agents = data.get("agents", {})
    if not isinstance(agents, dict):
        agents = {}

    # #135: jarvis.json 顶层 plugins 段（per-plugin enabled / path 覆盖）；原样保留（含未知键，
    # 零破坏现有配置）；非对象 fail-soft 置空并告警
    plugins = data.get("plugins", {})
    if not isinstance(plugins, dict):
        logging.warning("plugins 段应为对象，回落空配置: %r", plugins)
        plugins = {}

    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}

    rag_cfg = data.get("rag", {})
    if not isinstance(rag_cfg, dict):
        rag_cfg = {}

    execution_cfg = data.get("execution", {})
    if not isinstance(execution_cfg, dict):
        execution_cfg = {}
    try:
        max_steps = int(execution_cfg.get("max_steps", 200))
    except (TypeError, ValueError):
        max_steps = 200
    max_steps = max(10, min(max_steps, 9999))
    auto_compact_on_overflow = execution_cfg.get("auto_compact_on_overflow", True)
    if not isinstance(auto_compact_on_overflow, bool):
        logging.warning("execution.auto_compact_on_overflow 非布尔，回落默认 True: %r", auto_compact_on_overflow)
        auto_compact_on_overflow = True
    try:
        auto_compact_max_attempts = int(execution_cfg.get("auto_compact_max_attempts", 1))
    except (TypeError, ValueError):
        logging.warning("execution.auto_compact_max_attempts 非整数，回落默认 1: %r", execution_cfg.get("auto_compact_max_attempts"))
        auto_compact_max_attempts = 1
    auto_compact_max_attempts = max(0, min(auto_compact_max_attempts, 10))
    try:
        checkpoint_keep = int(execution_cfg.get("checkpoint_keep", 50))
    except (TypeError, ValueError):
        logging.warning("execution.checkpoint_keep 非整数，回落默认 50: %r", execution_cfg.get("checkpoint_keep"))
        checkpoint_keep = 50
    checkpoint_keep = max(1, min(checkpoint_keep, 10000))
    # #361: 回合边界自动快照开关（snapshot.auto；缺省 True，非布尔告警回落 True）
    snapshot_cfg = data.get("snapshot", {})
    if not isinstance(snapshot_cfg, dict):
        logging.warning("snapshot 段应为对象，回落缺省配置: %r", snapshot_cfg)
        snapshot_cfg = {}
    snapshot_auto = snapshot_cfg.get("auto", True)
    if not isinstance(snapshot_auto, bool):
        logging.warning("snapshot.auto 非布尔，回落默认 True: %r", snapshot_auto)
        snapshot_auto = True
    # #144 P0 护栏套件模块 A/D：工具结果护栏阈值 + checkpoint 高水位阈值（三键均可 jarvis.json 覆盖）
    try:
        tool_result_limit_kb = int(execution_cfg.get("tool_result_limit_kb", 64))
    except (TypeError, ValueError):
        logging.warning("execution.tool_result_limit_kb 非整数，回落默认 64: %r", execution_cfg.get("tool_result_limit_kb"))
        tool_result_limit_kb = 64
    tool_result_limit_kb = max(1, min(tool_result_limit_kb, 10240))
    try:
        read_file_block_above_mb = int(execution_cfg.get("read_file_block_above_mb", 10))
    except (TypeError, ValueError):
        logging.warning("execution.read_file_block_above_mb 非整数，回落默认 10: %r", execution_cfg.get("read_file_block_above_mb"))
        read_file_block_above_mb = 10
    read_file_block_above_mb = max(1, min(read_file_block_above_mb, 1024))
    try:
        checkpoint_warn_gb = int(execution_cfg.get("checkpoint_warn_gb", 1))
    except (TypeError, ValueError):
        logging.warning("execution.checkpoint_warn_gb 非整数，回落默认 1: %r", execution_cfg.get("checkpoint_warn_gb"))
        checkpoint_warn_gb = 1
    checkpoint_warn_gb = max(1, min(checkpoint_warn_gb, 4096))
    # #357: 编辑后自动格式化 + 单文件检查反馈（两键均可 jarvis.json execution 段覆盖）
    edit_feedback = execution_cfg.get("edit_feedback", True)
    if not isinstance(edit_feedback, bool):
        logging.warning("execution.edit_feedback 非布尔，回落默认 True: %r", edit_feedback)
        edit_feedback = True
    try:
        edit_feedback_max = int(execution_cfg.get("edit_feedback_max", 10))
    except (TypeError, ValueError):
        logging.warning("execution.edit_feedback_max 非整数，回落默认 10: %r", execution_cfg.get("edit_feedback_max"))
        edit_feedback_max = 10
    edit_feedback_max = max(1, min(edit_feedback_max, 50))

    # #346: 工作模式（顶层 mode；非法值告警回落 assistant——不炸启动）
    mode_raw = data.get("mode", "assistant")
    if not isinstance(mode_raw, str) or mode_raw not in ("assistant", "coding"):
        logging.warning(
            "jarvis.json mode 非法（应为 assistant/coding），回落 assistant: %r", mode_raw
        )
        mode_raw = "assistant"

    tui_cfg = data.get("tui", {})
    if not isinstance(tui_cfg, dict):
        tui_cfg = {}
    dream_cfg = data.get("dream", {})
    if not isinstance(dream_cfg, dict):
        dream_cfg = {}

    # #345 第二步：memory 注入模式（memory.inject：index 缺省常驻索引 / full 逃生门全文常驻）
    memory_cfg = data.get("memory", {})
    if not isinstance(memory_cfg, dict):
        logging.warning("memory 段应为对象，回落缺省配置: %r", memory_cfg)
        memory_cfg = {}
    memory_inject = str(memory_cfg.get("inject", "index")).strip().lower()
    if memory_inject not in ("index", "full"):
        logging.warning(
            "memory.inject 非法（应为 index/full），回落缺省 index: %r",
            memory_cfg.get("inject"),
        )
        memory_inject = "index"

    # #345 第三步：指令文件体积护栏（instructions.max_kb，缺省 32KB/文件）
    instructions_cfg = data.get("instructions", {})
    if not isinstance(instructions_cfg, dict):
        logging.warning("instructions 段应为对象，回落缺省配置: %r", instructions_cfg)
        instructions_cfg = {}
    try:
        instructions_max_kb = int(instructions_cfg.get("max_kb", 32))
    except (TypeError, ValueError):
        logging.warning("instructions.max_kb 非整数，回落缺省 32: %r", instructions_cfg.get("max_kb"))
        instructions_max_kb = 32
    if instructions_max_kb <= 0:
        logging.warning("instructions.max_kb 应为正整数，回落缺省 32: %r", instructions_max_kb)
        instructions_max_kb = 32
    # #359: 嵌套指令按需注入开关（缺省开；非布尔回落 True，share_agent_skills 同款容错）
    instructions_nested = instructions_cfg.get("nested", True)
    if not isinstance(instructions_nested, bool):
        logging.warning("instructions.nested 非布尔，回落默认 True: %r", instructions_nested)
        instructions_nested = True

    try:
        auto_compaction = int(data.get("auto_compaction", 0) or 0)
    except (TypeError, ValueError):
        logging.warning("auto_compaction 非整数，忽略: %r", data.get("auto_compaction"))
        auto_compaction = 0
    if auto_compaction < 0:
        auto_compaction = 0

    notifications_cfg = data.get("notifications", {})
    if not isinstance(notifications_cfg, dict):
        notifications_cfg = {}

    try:
        context_limit = int(data.get("context_limit", 131072) or 0)
    except (TypeError, ValueError):
        logging.warning("context_limit 非整数，忽略: %r", data.get("context_limit"))
        context_limit = 0
    if context_limit < 0:
        context_limit = 0

    _kfm_raw = data.get("keep_first_messages", 0)
    try:
        keep_first_messages = int(_kfm_raw)
    except (TypeError, ValueError):
        logging.warning("keep_first_messages 非整数，忽略: %r", _kfm_raw)
        keep_first_messages = 0
    if keep_first_messages < 0:
        keep_first_messages = 0

    # #360: compaction.keep_recent（压缩时最近逐字保留的消息条数；默认 6；非法/非正值告警回落 6）
    compaction_cfg = data.get("compaction")
    if not isinstance(compaction_cfg, dict):
        if compaction_cfg is not None:
            logging.warning("compaction 段非对象，忽略: %r", compaction_cfg)
        compaction_cfg = {}
    try:
        compaction_keep_recent = int(compaction_cfg.get("keep_recent", 6))
    except (TypeError, ValueError):
        logging.warning("compaction.keep_recent 非整数，回落默认 6: %r", compaction_cfg.get("keep_recent"))
        compaction_keep_recent = 6
    if compaction_keep_recent < 1:
        logging.warning("compaction.keep_recent 应为正整数，回落默认 6: %r", compaction_cfg.get("keep_recent"))
        compaction_keep_recent = 6

    goals_cfg = data.get("goals", {})
    if not isinstance(goals_cfg, dict):
        goals_cfg = {}
    try:
        goals_max_turns = int(goals_cfg.get("max_turns", 200))
    except (TypeError, ValueError):
        logging.warning("goals.max_turns 非整数，回落默认 200: %r", goals_cfg.get("max_turns"))
        goals_max_turns = 200
    goals_max_turns = max(0, min(goals_max_turns, 9999))

    # #24: goals.token_budget 缺省 None=不限；数值钳 [0, 9999999999]；非数字回落 None
    goals_token_budget = goals_cfg.get('token_budget')
    if goals_token_budget is not None:
        try:
            goals_token_budget = int(goals_token_budget)
        except (TypeError, ValueError):
            logging.warning('goals.token_budget 非整数，回落不限: %r', goals_token_budget)
            goals_token_budget = None
        else:
            goals_token_budget = max(0, min(goals_token_budget, 9999999999))

    # #402: goals.complete_audit 缺省 True（两段式 complete：complete 前 verify 审计）；
    # 非布尔回落默认 + warning（edit_feedback 同款严格布尔判定）
    goals_complete_audit = goals_cfg.get("complete_audit", True)
    if not isinstance(goals_complete_audit, bool):
        logging.warning("goals.complete_audit 非布尔，回落默认 True: %r", goals_complete_audit)
        goals_complete_audit = True
    # #404: goals.progress_every_turns 缺省 10（= goals.PROGRESS_EVERY_TURNS_DEFAULT）；
    # 数值钳 [0, 9999]（0=从不索取）；非数字回落默认 + warning
    try:
        goals_progress_every_turns = int(goals_cfg.get("progress_every_turns", 10))
    except (TypeError, ValueError):
        logging.warning("goals.progress_every_turns 非整数，回落默认 10: %r", goals_cfg.get("progress_every_turns"))
        goals_progress_every_turns = 10
    goals_progress_every_turns = max(0, min(goals_progress_every_turns, 9999))

    # #406: goals.no_progress_repeat 缺省 4（= goals.NO_PROGRESS_REPEAT_DEFAULT，
    # 同工具+同参数+同结果连续重复阈值）；数值钳 [0, 9999]（0=检测 1 禁用）；
    # 非数字回落默认 + warning
    try:
        goals_no_progress_repeat = int(goals_cfg.get("no_progress_repeat", 4))
    except (TypeError, ValueError):
        logging.warning("goals.no_progress_repeat 非整数，回落默认 4: %r", goals_cfg.get("no_progress_repeat"))
        goals_no_progress_repeat = 4
    goals_no_progress_repeat = max(0, min(goals_no_progress_repeat, 9999))
    # #406: goals.no_change_turns 缺省 8（= goals.NO_CHANGE_TURNS_DEFAULT，
    # 零文件变更连续轮数阈值）；数值钳 [0, 9999]（0=检测 2 禁用）；非数字回落默认 + warning
    try:
        goals_no_change_turns = int(goals_cfg.get("no_change_turns", 8))
    except (TypeError, ValueError):
        logging.warning("goals.no_change_turns 非整数，回落默认 8: %r", goals_cfg.get("no_change_turns"))
        goals_no_change_turns = 8
    goals_no_change_turns = max(0, min(goals_no_change_turns, 9999))

    # #379: merge_queue 段（auto 档位缺省 False = 红线：合并前必弹卡；坏值回落
    # 默认 + warning；非 dict 段 → 全缺省不崩。档位只能用户显式写这里开启）
    mq_cfg = data.get("merge_queue", {})
    if not isinstance(mq_cfg, dict):
        if mq_cfg is not None:
            logging.warning("merge_queue 段非对象，忽略: %r", mq_cfg)
        mq_cfg = {}

    def _mq_bool(key: str, default: bool) -> bool:
        value = mq_cfg.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in ("", "false", "0", "no", "off")
        if value is None:
            return default
        return bool(value)

    def _mq_float(key: str, default: float) -> float:
        try:
            return float(mq_cfg.get(key, default))
        except (TypeError, ValueError):
            logging.warning(
                "merge_queue.%s 非数字，回落默认 %s: %r", key, default, mq_cfg.get(key)
            )
            return default

    mq_auto = _mq_bool("auto", False)
    mq_skip_independent = _mq_bool("skip_independent", False)
    mq_merge_method = str(mq_cfg.get("merge_method", "squash"))
    if mq_merge_method not in ("squash", "rebase", "merge"):
        logging.warning("merge_queue.merge_method 非法，回落默认 squash: %r", mq_merge_method)
        mq_merge_method = "squash"
    mq_verify_main_cmd = mq_cfg.get("verify_main_cmd", "python scripts/check.py --fast")
    if not isinstance(mq_verify_main_cmd, str):
        logging.warning("merge_queue.verify_main_cmd 非字符串，回落默认: %r", mq_verify_main_cmd)
        mq_verify_main_cmd = "python scripts/check.py --fast"
    mq_poll_interval = _mq_float("poll_interval", 30.0)
    mq_poll_max_interval = _mq_float("poll_max_interval", 120.0)
    mq_ci_timeout = _mq_float("ci_timeout", 3600.0)

    # #364: subagent.max_background 缺省 2；非整数回落默认 + warning；钳 [0, 50]
    subagent_cfg = data.get("subagent", {})
    if not isinstance(subagent_cfg, dict):
        logging.warning("subagent 段非对象，忽略: %r", subagent_cfg)
        subagent_cfg = {}
    try:
        subagent_max_background = int(subagent_cfg.get("max_background", 2))
    except (TypeError, ValueError):
        logging.warning(
            "subagent.max_background 非整数，回落默认 2: %r", subagent_cfg.get("max_background")
        )
        subagent_max_background = 2
    subagent_max_background = max(0, min(subagent_max_background, 50))

    share_agent_skills = data.get("share_agent_skills", True)
    if not isinstance(share_agent_skills, bool):
        logging.warning("share_agent_skills 非布尔，回落默认 True: %r", share_agent_skills)
        share_agent_skills = True
    # #160: mcp_enabled 缺省 True（配了 servers 即生效）；非布尔 fail-soft 回落 True 并告警
    mcp_enabled = data.get("mcp_enabled", True)
    if not isinstance(mcp_enabled, bool):
        logging.warning("mcp_enabled 非布尔，回落默认 True: %r", mcp_enabled)
        mcp_enabled = True

    # #111: /model 模型候选（jarvis.json models 段；条目 str 或 {"name":..., "reasoning":...}；
    # 归一为 {name, reasoning|None}，坏条目丢弃并告警；缺省空列表 = 现状零变化）
    models_raw = data.get("models", [])
    if not isinstance(models_raw, list):
        logging.warning("models 段非列表，忽略: %r", models_raw)
        models_raw = []
    models: list = []
    for _i, _entry in enumerate(models_raw):
        if isinstance(_entry, str):
            _name = _entry.strip()
            if _name:
                models.append({"name": _name})
        elif isinstance(_entry, dict):
            _name = str(_entry.get("name") or "").strip()
            if not _name:
                logging.warning("models[%d] 缺非空 name，跳过: %r", _i, _entry)
                continue
            _reasoning = _entry.get("reasoning")
            models.append(
                {"name": _name, "reasoning": _reasoning.strip() if isinstance(_reasoning, str) and _reasoning.strip() else None}
            )
        else:
            logging.warning("models[%d] 非 str/dict，跳过: %r", _i, _entry)

    # #18: 裁决层配置（proxy.review 段；缺失/非 dict 一律补齐缺省，纯 expand）
    proxy_cfg = data.get("proxy")
    if not isinstance(proxy_cfg, dict):
        proxy_cfg = {}
    proxy_review = resolve_proxy_review(proxy_cfg.get("review"))
    # #52: 三档判定用户规则（proxy.safe_rules / proxy.danger_rules，原样透传；缺键 = None = 仅内置表）
    proxy_safe_rules = proxy_cfg.get("safe_rules")
    proxy_danger_rules = proxy_cfg.get("danger_rules")
    # #121 P2: execution-trust tier policy table (proxy.tiers)
    proxy_tiers = resolve_proxy_tiers(proxy_cfg.get("tiers"))
    # #149 工单 01: 地板清单（原样透传，注入时归一）+ neutral_as 旋钮（缺省 n）
    from src.proxy_decide import normalize_neutral_as
    proxy_floor_patterns = proxy_cfg.get("floor_patterns")
    proxy_neutral_as = normalize_neutral_as(proxy_cfg.get("neutral_as"))
    # #126 P4b: 硬沙箱配置（jarvis.json 顶层 sandbox 键，非 proxy 段）
    sandbox = resolve_sandbox_config(data.get("sandbox"))
    pricing_cfg = data.get("pricing")
    if not isinstance(pricing_cfg, dict):
        pricing_cfg = {}

    cfg = Config(
        project_root=root,
        base_url=base_url,
        api_key=api_key,
        model_id=model_id,
        tavily_key=tavily_key,
        vault_path=vault,
        memory_dir=memory,
        checkpoint_db=checkpoint_db,
        schedules_dir=schedules_dir,
        skills=skills,
        mcps=mcps,
        permissions=data.get("permissions", {}),
        hooks=hooks,
        agents=agents,
        plugins=plugins,
        rag_ollama_base_url=str(rag_cfg.get("ollama_base_url", "http://localhost:11434")),
        rag_embed_model=str(rag_cfg.get("embed_model", "quentinz/bge-small-zh-v1.5")),
        execution_max_steps=max_steps,
        execution_tool_result_limit_kb=tool_result_limit_kb,
        execution_read_file_block_above_mb=read_file_block_above_mb,
        execution_checkpoint_warn_gb=checkpoint_warn_gb,
        execution_edit_feedback=edit_feedback,
        execution_edit_feedback_max=edit_feedback_max,
        tui=tui_cfg,
        model_image_input=str(model_cfg.get("image_input", "auto")),
        reasoning_passthrough=reasoning_passthrough,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        model_small=model_small,
        subagent_max_background=subagent_max_background,
        mode=mode_raw,
        model_profiles=model_profiles_raw,
        dream=dream_cfg,
        auto_compaction=auto_compaction,
        notifications=notifications_cfg,
        context_limit=context_limit,
        keep_first_messages=keep_first_messages,
        compaction_keep_recent=compaction_keep_recent,
        goals_max_turns=goals_max_turns,
        goals_token_budget=goals_token_budget,
        goals_complete_audit=goals_complete_audit,
        goals_progress_every_turns=goals_progress_every_turns,
        goals_no_progress_repeat=goals_no_progress_repeat,
        goals_no_change_turns=goals_no_change_turns,
        mq_auto=mq_auto,
        mq_merge_method=mq_merge_method,
        mq_skip_independent=mq_skip_independent,
        mq_verify_main_cmd=mq_verify_main_cmd,
        mq_poll_interval=mq_poll_interval,
        mq_poll_max_interval=mq_poll_max_interval,
        mq_ci_timeout=mq_ci_timeout,
        share_agent_skills=share_agent_skills,
        mcp_enabled=mcp_enabled,
        proxy_review=proxy_review,
        proxy_safe_rules=proxy_safe_rules,
        proxy_danger_rules=proxy_danger_rules,
        proxy_tiers=proxy_tiers,
        proxy_floor_patterns=proxy_floor_patterns,
        proxy_neutral_as=proxy_neutral_as,
        # #126 P4b
        sandbox=sandbox,
        execution_auto_compact_on_overflow=auto_compact_on_overflow,
        execution_auto_compact_max_attempts=auto_compact_max_attempts,
        execution_checkpoint_keep=checkpoint_keep,
        snapshot_auto=snapshot_auto,
        pricing=pricing_cfg,
        models=models,
        memory_inject=memory_inject,
        instructions_max_kb=instructions_max_kb,
        instructions_nested=instructions_nested,
    )
    ensure_user_home()
    if sync_runtime:
        set_runtime_project_root(cfg.project_root)
    return cfg


def save_auto_compaction(value: int) -> Path:
    """把 auto_compaction 阈值写回**全局** jarvis.json（~/.jarvis/jarvis.json）。

    auto_compaction 是全局配置，对所有项目统一生效（非项目级）：
    - load_config 合并语义 = 全局打底 + 项目覆盖；写全局级即所有项目默认值，
      项目级 jarvis.json 若显式配置了 auto_compaction 则该项目仍覆盖全局值
      （读取时合并决定，写盘路径不做项目级写入）；
    - 负值钳 0（与 load_config 解析规则一致）；全局文件其余键原样保留。
    不改内存 Config——下次 agent 重建（切换项目/重启应用）时生效。
    返回实际写入路径，供调用方展示。
    """
    n = int(value)
    if n < 0:
        n = 0
    ensure_user_home()
    target = resolve_user_jarvis_json()
    data: dict = {}
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (json.JSONDecodeError, OSError):
            logging.warning("既有全局 jarvis.json 不可读，仅写回 auto_compaction: %s", target)
    data["auto_compaction"] = n
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def save_plugin_enabled(project_root: Path, name: str, enabled: bool) -> Path:
    """#136: /plugins on|off — 写回项目级 jarvis.json 的 plugins.<name>.enabled。

    读-改-写只动目标段（条目内未知键保留，文件其余顶层键原样）；
    项目 jarvis.json 不存在则新建（plugins 段为唯一内容）；不改内存 Config，下次重启生效。
    既有文件顶层非对象/不可解析则抛 ValueError 不覆盖。返回写入路径。
    """
    target = resolve_jarvis_json(Path(project_root))
    data: dict = {}
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            raise ValueError(
                f"既有项目 jarvis.json 不可解析，写回中止：{target} ({exc})"
            ) from exc
        if not isinstance(raw, dict):
            raise ValueError(f"项目 jarvis.json 顶层必须为对象(dict)，无法写回 plugins：{target}")
        data = raw
    section = data.get("plugins")
    if not isinstance(section, dict):
        section = {}
    entry = section.get(name)
    if not isinstance(entry, dict):
        entry = {}
    entry["enabled"] = bool(enabled)
    section[name] = entry
    data["plugins"] = section
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target
