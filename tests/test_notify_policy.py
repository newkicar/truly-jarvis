"""notify_policy / notify_channels 单测（gui bgnotify：任务完成三通道通知内核）。

纯内存 + monkeypatch 平台 seam（notify_channels 的 _is_windows / _message_beep /
_powershell），不触网、不弹窗、不跑真 PowerShell；不用 tmp_path（自建目录纪律）。
#97 例外：真 PlaySoundW seam 仅 Windows（skipif）——调用缺失文件，不发声、不写盘。
"""
import os
import tempfile
import threading

import pytest

from src.gui import notify_channels as nc
from src.gui import notify_policy as npol

# ---------- NotificationPolicy.from_config ----------


def test_from_config_non_dict_defaults():
    for raw in (None, "x", [1], 42):
        pol = npol.NotificationPolicy.from_config(raw)
        assert pol.sound is True
        assert pol.voice is False
        assert pol.email is False
        assert pol.email_cfg == {}


def test_from_config_bool_coercion():
    raw = {"sound": "yes", "voice": 0, "email": 1, "email_cfg": {"to": "a@b.c"}}
    pol = npol.NotificationPolicy.from_config(raw)
    assert pol.sound is True
    assert pol.voice is False
    assert pol.email is True
    assert pol.email_cfg == {"to": "a@b.c"}


def test_from_config_email_cfg_non_dict():
    pol = npol.NotificationPolicy.from_config({"email": True, "email_cfg": [1]})
    assert pol.email is True
    assert pol.email_cfg == {}


# ---------- TaskDoneEvent 缺省标题 ----------


def test_event_title_scheduled():
    ev = npol.TaskDoneEvent(kind="scheduled", thread_id="sched-rep")
    assert ev.title == "定时任务 rep 完成"
    ev2 = npol.TaskDoneEvent(kind="scheduled", thread_id="sched-rep", ok=False)
    assert ev2.title == "定时任务 rep 失败"
    ev3 = npol.TaskDoneEvent(kind="scheduled", thread_id="rawid")
    assert ev3.title == "定时任务 rawid 完成"


def test_event_title_chat_and_explicit():
    assert npol.TaskDoneEvent().title == "会话回合完成"
    assert npol.TaskDoneEvent(ok=False).title == "会话回合失败"
    assert npol.TaskDoneEvent(title="自定义").title == "自定义"


# ---------- 各通道文案 ----------


def test_voice_text():
    ev = npol.TaskDoneEvent()
    assert npol.voice_text(ev) == ev.title
    ev2 = npol.TaskDoneEvent(detail="结果文件：t1.md")
    assert npol.voice_text(ev2) == f"{ev2.title}，详情：{ev2.detail}"
    ev3 = npol.TaskDoneEvent()
    ev3.title = ""
    assert npol.voice_text(ev3) == "任务完成"


def test_email_subject():
    ev = npol.TaskDoneEvent()
    assert npol.email_subject(ev) == f"[JARVIS] {ev.title}"
    ev2 = npol.TaskDoneEvent(root="C:\\proj")
    assert npol.email_subject(ev2) == f"[JARVIS] {ev2.title}（C:\\proj）"


def test_email_content_scheduled():
    ev = npol.TaskDoneEvent(kind="scheduled", thread_id="sched-t1", root="P:", detail="vault/Inbox/t1.md")
    lines = npol.email_content(ev).split("\n")
    assert lines[0] == f"标题：{ev.title}"
    assert lines[1] == "项目：P:"
    assert lines[2] == "会话/任务：t1"
    assert lines[3] == "结果文件：vault/Inbox/t1.md"
    assert lines[4] == "状态：成功"


def test_email_content_chat_no_detail():
    ev = npol.TaskDoneEvent(thread_id="abc", ok=False)
    lines = npol.email_content(ev).split("\n")
    assert len(lines) == 5
    assert lines[1] == "项目：-"
    assert lines[2] == "会话：abc"
    assert lines[3] == "结果：-（无补充信息）"
    assert lines[4] == "状态：失败"


def test_email_content_scheduled_non_sched_prefix_thread():
    ev = npol.TaskDoneEvent(kind="scheduled", thread_id="rawtid")
    assert npol.email_content(ev).split("\n")[2] == "会话/任务：rawtid"


# ---------- TaskNotifier.fire ----------


def _rec():
    def fn(*args):
        fn.calls.append(args)
        return "ok"

    fn.calls = []
    return fn


def test_fire_all_channels():
    sound, voice, email = _rec(), _rec(), _rec()
    pol = npol.NotificationPolicy(sound=True, voice=True, email=True, email_cfg={"to": "a@b.c"})
    n = npol.TaskNotifier({"sound": sound, "voice": voice, "email": email}, pol)
    ev = npol.TaskDoneEvent(thread_id="abc", detail="结果：x.md")
    res = n.fire(ev)
    assert res == {"sound": "ok", "voice": "ok", "email": "ok"}
    assert sound.calls == [("", 1)]  # #81：sound hook 带 (completionSoundPath, playCount)
    assert voice.calls == [(npol.voice_text(ev),)]
    assert email.calls == [("a@b.c", npol.email_subject(ev), npol.email_content(ev))]


def test_fire_hook_nonstr_returns_ok():
    def ret_none(*args):
        return None

    def ret_int(*args):
        return 3

    def ret_list(*args):
        return [1]

    pol = npol.NotificationPolicy(sound=True, voice=True, email=True, email_cfg={"to": "a@b.c"})
    n = npol.TaskNotifier({"sound": ret_none, "voice": ret_int, "email": ret_list}, pol)
    res = n.fire(npol.TaskDoneEvent())
    assert res == {"sound": "ok", "voice": "ok", "email": "ok"}


def test_fire_hook_raise_becomes_error_status():
    def boom(*args):
        raise ValueError("boom")

    pol = npol.NotificationPolicy(sound=True)
    n = npol.TaskNotifier({"sound": boom}, pol)
    assert n.fire(npol.TaskDoneEvent())["sound"] == "error:boom"


def test_fire_disabled_channels_not_called():
    sound, voice, email = _rec(), _rec(), _rec()
    n = npol.TaskNotifier({"sound": sound, "voice": voice, "email": email})  # 缺省 policy：仅 sound 开
    res = n.fire(npol.TaskDoneEvent())
    assert res == {"sound": "ok", "voice": "disabled", "email": "disabled"}
    assert sound.calls and not voice.calls and not email.calls


def test_fire_email_no_recipient_skips_hook():
    email = _rec()
    pol = npol.NotificationPolicy(sound=False, email=True)  # email_cfg 缺省 → to 空
    n = npol.TaskNotifier({"email": email}, pol)
    res = n.fire(npol.TaskDoneEvent())
    assert res["email"] == "skipped:no-recipient"
    assert res["sound"] == "disabled"
    assert not email.calls


def test_fire_missing_hook():
    pol = npol.NotificationPolicy(sound=True, voice=True, email=True, email_cfg={"to": "a@b.c"})
    n = npol.TaskNotifier({}, pol)
    res = n.fire(npol.TaskDoneEvent())
    assert all(v == "error:missing-hook" for v in res.values())


def test_notifier_without_policy_defaults_sound_on():
    sound = _rec()
    n = npol.TaskNotifier({"sound": sound})
    assert n.policy is None
    res = n.fire(npol.TaskDoneEvent())
    assert res["sound"] == "ok"
    assert res["voice"] == "disabled"
    assert res["email"] == "disabled"


# ---------- notify_channels 平台 seam ----------


def test_play_sound_windows(monkeypatch):
    calls = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_message_beep", lambda: calls.append(1))
    assert nc.play_sound() == "ok"
    assert calls == [1]


def test_play_sound_non_windows_skipped(monkeypatch):
    calls = []
    monkeypatch.setattr(nc, "_is_windows", lambda: False)
    monkeypatch.setattr(nc, "_message_beep", lambda: calls.append(1))
    assert nc.play_sound() == "skipped-non-windows"
    assert calls == []


def test_play_sound_beep_error(monkeypatch):
    monkeypatch.setattr(nc, "_is_windows", lambda: True)

    def boom():
        raise Exception("no winmm")

    monkeypatch.setattr(nc, "_message_beep", boom)
    assert nc.play_sound() == "error:no winmm"


def test_speak_windows_script(monkeypatch):
    scripts = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_powershell", lambda s: scripts.append(s) or "done")
    assert nc.speak("任务 j1 完成") == "ok"
    assert "System.Speech" in scripts[0]
    assert "$s.Speak('任务 j1 完成')" in scripts[0]


def test_speak_non_windows_skipped(monkeypatch):
    scripts = []
    monkeypatch.setattr(nc, "_is_windows", lambda: False)
    monkeypatch.setattr(nc, "_powershell", lambda s: scripts.append(s) or "done")
    assert nc.speak("x") == "skipped-non-windows"
    assert scripts == []


def test_speak_powershell_error(monkeypatch):
    monkeypatch.setattr(nc, "_is_windows", lambda: True)

    def boom(s):
        raise RuntimeError("ps down")

    monkeypatch.setattr(nc, "_powershell", boom)
    assert nc.speak("x") == "error:ps down"


def test_email_empty_to_before_platform(monkeypatch):
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    assert nc.send_outlook_email("", "s", "b") == "skipped:no-recipient"
    monkeypatch.setattr(nc, "_is_windows", lambda: False)
    assert nc.send_outlook_email("", "s", "b") == "skipped:no-recipient"


def test_email_windows_script(monkeypatch):
    scripts = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_powershell", lambda s: scripts.append(s) or "done")
    assert nc.send_outlook_email("a@b.c", "s'u", "body") == "ok"
    script = scripts[0]
    assert "Outlook.Application" in script
    assert "$m = $o.CreateItem(0);" in script
    assert "$m.To = 'a@b.c'" in script
    assert "$m.Subject = 's''u'" in script
    assert "$m.Send()" in script


def test_email_non_windows_skipped(monkeypatch):
    scripts = []
    monkeypatch.setattr(nc, "_is_windows", lambda: False)
    monkeypatch.setattr(nc, "_powershell", lambda s: scripts.append(s) or "done")
    assert nc.send_outlook_email("a@b.c", "s", "b") == "skipped-non-windows"
    assert scripts == []


def test_email_powershell_error(monkeypatch):
    monkeypatch.setattr(nc, "_is_windows", lambda: True)

    def boom(s):
        raise RuntimeError("Outlook not found")

    monkeypatch.setattr(nc, "_powershell", boom)
    assert nc.send_outlook_email("a@b.c", "s", "b") == "error:Outlook not found"


def test_ps_literal_doubles_quotes():
    assert nc._ps_literal("a'b") == "'a''b'"
    assert nc._ps_literal("plain") == "'plain'"


def test_make_hooks_identity():
    h = nc.make_hooks()
    assert set(h) == {"sound", "voice", "email"}
    assert h["sound"] is nc.play_sound
    assert h["voice"] is nc.speak
    assert h["email"] is nc.send_outlook_email


# ---------- #81 play_sound：wav 路径 + 播放次数（决策表） ----------


def _self_dir() -> str:
    """自建目录纪律（禁 tmp_path）：系统 temp 下唯一命名目录。"""
    base = os.path.join(tempfile.gettempdir(), f"jarvis_notify_{os.getpid()}")
    os.makedirs(base, exist_ok=True)
    return base


def _make_fake_wav(name: str = "ok.wav") -> str:
    """假 wav = 44 字节合法文件头（RIFF+WAVE+fmt 16B+data 0 长）。"""
    blob = b"RIFF" + (36).to_bytes(4, "little") + b"WAVE"
    blob += b"fmt " + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
    blob += (44100).to_bytes(4, "little") + (88200).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    blob += b"data" + (0).to_bytes(4, "little")
    assert len(blob) == 44
    fp = os.path.join(_self_dir(), name)
    with open(fp, "wb") as f:
        f.write(blob)
    return fp


def test_play_sound_count_zero_fully_silent(monkeypatch):
    calls = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_message_beep", lambda: calls.append("beep"))
    def fake_wav(p, c):
        calls.append(("wav", p, c))

    monkeypatch.setattr(nc, "play_wav_file", fake_wav)
    assert nc.play_sound("a.wav", 0) == "silent"
    assert nc.play_sound("", 0) == "silent"
    assert calls == []


def test_play_sound_empty_path_default_zero_change(monkeypatch):
    beeps = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_message_beep", lambda: beeps.append(1))
    assert nc.play_sound() == "ok"
    assert nc.play_sound("", 3) == "ok"
    assert beeps == [1, 1]


def test_play_sound_missing_file_falls_back_to_beep(monkeypatch):
    beeps = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_message_beep", lambda: beeps.append(1))
    r = nc.play_sound(os.path.join(_self_dir(), "not-there.wav"), 2)
    assert r == "fallback-beep"
    assert beeps == [1]


def test_play_sound_non_wav_falls_back_to_beep(monkeypatch):
    beeps = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "_message_beep", lambda: beeps.append(1))
    mp3 = os.path.join(_self_dir(), "music.mp3")
    with open(mp3, "wb") as f:
        f.write(b"\x49D3")
    assert nc.play_sound(mp3, 1) == "fallback-beep"
    assert beeps == [1]


def test_play_sound_wav_spawns_daemon_thread(monkeypatch):
    wav = _make_fake_wav("ok.wav")
    recorded = []
    monkeypatch.setattr(nc, "_is_windows", lambda: True)
    monkeypatch.setattr(nc, "play_wav_file", lambda p, c: recorded.append((p, c)))
    assert nc.play_sound(wav, 3) == "ok"
    nc.join_sound_threads()
    assert recorded == [(wav, 3)]


def test_play_wav_file_serial_breaks_on_failed_play(monkeypatch):
    played = []

    def fake_once(path):
        played.append(path)
        return 0 if len(played) == 3 else 1

    monkeypatch.setattr(nc, "_winmm_play_once", fake_once)
    nc.play_wav_file("x.wav", 5)
    assert len(played) == 3


# ---------- #97：PlaySoundW 完整阻塞（补偿 sleep 删除）+ policy 两路径日志 ----------


def test_play_wav_file_sequential_no_compensation(monkeypatch):
    """#97：PlaySoundW 完整阻塞后无补偿 sleep，按 count 次背靠背串行播放。"""
    played = []
    monkeypatch.setattr(nc, "_winmm_play_once", lambda p: played.append(p) or 1)
    nc.play_wav_file("x.wav", 2)
    assert played == ["x.wav", "x.wav"]


def test_wav_duration_helper_removed():
    """#97：#87 补偿 sleep 依赖的 _wav_duration_seconds 已随冗余删除。"""
    assert not hasattr(nc, "_wav_duration_seconds")


@pytest.mark.skipif(os.name != "nt", reason="真 winmm 仅 Windows")
def test_winmm_play_once_w_argtypes():
    """#97：真 PlaySoundW seam——缺失文件不崩、返回 bool；argtypes/restype 已按 W 版设置。"""
    import ctypes

    result = nc._winmm_play_once(os.path.join(_self_dir(), "nope97.wav"))
    assert isinstance(result, bool)  # 缺失文件不崩、返回 bool（Windows 缺失文件 PlaySoundW 静默返回 1，值不定，不硬断 False）
    w = ctypes.windll.winmm.PlaySoundW
    assert list(w.argtypes) == [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
    assert w.restype is ctypes.c_int


def test_play_wav_file_cross_thread_serialized(monkeypatch):
    """#97 保留 #87 锁语义：_play_lock 挡住后续线程，释放后才起播。"""
    calls = []

    def fake_once(path):
        calls.append(path)
        return 1

    monkeypatch.setattr(nc, "_winmm_play_once", fake_once)

    with nc._play_lock:  # 主线程占住锁（模拟前一段通知在播）
        th = threading.Thread(target=nc.play_wav_file, args=("x.wav", 1), daemon=True)
        th.start()
        th.join(timeout=1.0)
        assert th.is_alive()  # 被 _play_lock 挡住，未起播
        assert calls == []
    th.join(timeout=2.0)  # 释放锁后跑完
    assert not th.is_alive()
    assert calls == ["x.wav"]


def test_policy_log_line_paths():
    """#97：完成音在、审批音缺失 → 各态文案。"""
    ok = _make_fake_wav("log-ok.wav")
    missing = os.path.join(_self_dir(), "log-missing.wav")
    pol = npol.NotificationPolicy(completion_sound_path=ok, fallback_sound_path=missing)
    line = npol.policy_log_line(pol)
    assert line.startswith("[notify-policy]")
    assert ok in line
    assert "文件缺失" in line


def test_policy_log_line_empty_paths_hint_beep():
    """#97：两路径均空（缺省）→ 双「系统 beep」提示，无缺失警示。"""
    line = npol.policy_log_line(npol.NotificationPolicy())
    assert line.startswith("[notify-policy]")
    assert line.count("空 → 系统 beep") == 2
    assert "文件缺失" not in line

