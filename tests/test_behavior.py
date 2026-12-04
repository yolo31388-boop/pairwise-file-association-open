"""按六个真实故障场景验证修复语义，另加事件管线行为测试。"""

import json
import threading
import time

import pytest

import desktop.fileassoc as mod
from desktop.fileassoc import (
    AssocRegistration,
    FileInstanceChannel,
    ForwardResult,
    LoadState,
    MemoryInstanceChannel,
    OpenOutcome,
    PathAvailability,
    VirtualFS,
)


# ---------------------------------------------------------------------------
# 1. 编码按探测识别
# ---------------------------------------------------------------------------

class TestEncodingDetect:
    def test_utf8_bom(self):
        result = mod.fas_encoding_detect("你好，世界".encode("utf-8-sig"))
        assert result.encoding == "utf-8"
        assert result.has_bom and result.method == "bom"
        assert result.confidence == 1.0
        assert result.decoded == "你好，世界"

    def test_utf16_le_bom(self):
        data = "hello".encode("utf-16")  # 本机 LE + BOM
        result = mod.fas_encoding_detect(data)
        assert result.encoding == "utf-16-le"
        assert result.method == "bom"
        assert result.decoded == "hello"

    def test_plain_utf8_strict(self):
        result = mod.fas_encoding_detect("café".encode("utf-8"))
        assert result.encoding == "utf-8"
        assert result.method == "strict"
        assert result.decoded == "café"

    def test_gbk_detected_with_cjk_evidence(self):
        # 老的中文 Windows 文本，无 BOM
        result = mod.fas_encoding_detect("中文文件内容".encode("gbk"))
        assert result.encoding == "gb18030"
        assert "中文" in result.decoded

    def test_gb2312_short_sample_not_hijacked_by_korean(self):
        result = mod.fas_encoding_detect("计算机软件".encode("gb2312"))
        assert result.encoding == "gb18030"
        assert result.decoded == "计算机软件"

    def test_gbk_half_width_kana_trap_stays_chinese(self):
        # GBK 双字节落进 Shift-JIS 半角假名区，不能误判成日文
        result = mod.fas_encoding_detect("占用中的内容".encode("gbk"))
        assert result.encoding == "gb18030"
        assert result.decoded == "占用中的内容"

    def test_big5_traditional(self):
        result = mod.fas_encoding_detect("繁體中文測試文件內容".encode("big5"))
        assert result.encoding == "big5"
        assert result.decoded == "繁體中文測試文件內容"

    def test_shift_jis_requires_full_width_kana(self):
        result = mod.fas_encoding_detect("こんにちは世界".encode("shift_jis"))
        assert result.encoding == "shift_jis"
        assert result.decoded == "こんにちは世界"

    def test_euc_kr_hangul(self):
        result = mod.fas_encoding_detect("안녕하세요세계".encode("euc-kr"))
        assert result.encoding == "euc-kr"
        assert result.decoded == "안녕하세요세계"

    def test_long_corpus_all_four_east_asian_codecs(self):
        cases = [
            ("gb18030", "编码探测识别关联注册生效单实例转发只读打开骨架先行路径可用性校验".encode("gb18030")),
            ("big5", "編碼探測識別關聯註冊生效單實例轉發隻讀開啟骨架先行路徑可用性校驗".encode("big5")),
            ("shift_jis", "こんにちは世界ファイルを開く保存して終了するアプリケーション".encode("shift_jis")),
            ("euc-kr", "안녕하세요세계파일열기저장종료애플리케이션설정화면".encode("euc-kr")),
        ]
        for codec, data in cases:
            result = mod.fas_encoding_detect(data)
            assert result.decoded == data.decode(codec), codec
            assert result.encoding == codec

    def test_random_bytes_never_raises(self):
        import random

        rng = random.Random(7)
        for _ in range(100):
            data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 96)))
            result = mod.fas_encoding_detect(data)
            assert isinstance(result.decoded, str)
            assert 0.0 <= result.confidence <= 1.0

    def test_western_high_bytes_not_misdetected_as_cjk(self):
        # gb18030 能"解码"任意字节，但没有 CJK 证据时不能误判成中文
        data = "café résumé naïve".encode("cp1252")
        result = mod.fas_encoding_detect(data)
        assert result.encoding == "windows-1252"
        assert result.decoded == "café résumé naïve"

    def test_empty_input(self):
        result = mod.fas_encoding_detect(b"")
        assert result.encoding == "utf-8"
        assert result.method == "empty"
        assert result.decoded == ""

    def test_latin1_never_raises_on_garbage(self):
        result = mod.fas_encoding_detect(b"\xff\xfe\x80\x81")
        # 该样本含 BOM 模式时走 UTF-16；无论如何必须返回可解码文本
        assert isinstance(result.decoded, str)
        assert result.confidence >= 0.0


# ---------------------------------------------------------------------------
# 2. 关联按注册生效
# ---------------------------------------------------------------------------

class TestRegisterAssoc:
    def test_register_and_verify(self):
        store = {}
        result = mod.fas_register_assoc("txt", store=store)
        assert isinstance(result, AssocRegistration)
        assert result.ok and result.verified
        assert result.ext == ".txt"
        assert store["extension"][".txt"]["app_id"] == result.app_id
        assert store["mimetype"][result.mime] == result.app_id
        assert mod.query_assoc("txt", store=store)["app_id"] == result.app_id

    def test_re_registration_keeps_previous(self):
        store = {}
        first = mod.fas_register_assoc(".log", app_id="app-a", store=store)
        second = mod.fas_register_assoc("LOG", app_id="app-b", store=store)
        assert second.verified
        assert second.previous == first.__dict__ or second.previous["app_id"] == "app-a"
        assert mod.query_assoc(".log", store=store)["app_id"] == "app-b"

    def test_invalid_extension_rejected(self):
        for bad in ("", ".", None, "   ", ".tx\x00t"):
            result = mod.fas_register_assoc(bad, store={})
            assert not result.ok and not result.verified

    def test_default_store_isolated_from_injected(self):
        injected = {}
        mod.fas_register_assoc("md", app_id="x", store=injected)
        # 注入存储不能泄漏到默认进程存储
        assert mod.query_assoc(".md") is None
        assert injected["extension"][".md"]["app_id"] == "x"


# ---------------------------------------------------------------------------
# 3. 打开按单实例转发
# ---------------------------------------------------------------------------

class TestSingleInstance:
    def setup_method(self):
        MemoryInstanceChannel.reset_all()

    def test_first_instance_is_primary(self):
        result = mod.fas_single_instance("a.txt", pid=1001)
        assert isinstance(result, ForwardResult)
        assert result.role == "primary"
        assert not result.forwarded
        assert result.delivered_paths == ("a.txt",)

    def test_second_instance_forwards_and_primary_drains(self):
        channel = MemoryInstanceChannel()
        primary = mod.fas_single_instance("a.txt", channel=channel, pid=2001)
        assert primary.role == "primary"

        secondary = mod.fas_single_instance(
            ("b.txt", "c.txt"), channel=channel, pid=2002
        )
        assert secondary.role == "secondary"
        assert secondary.forwarded
        assert secondary.primary_pid == 2001
        assert secondary.delivered_paths == ("b.txt", "c.txt")

        # 主实例取到两份请求，在同一窗口处理，避免多实例互覆
        messages = channel.drain()
        assert len(messages) == 2
        assert messages[1]["paths"] == ("b.txt", "c.txt")
        # drain 后队列清空
        assert channel.drain() == []

    def test_three_files_one_request_one_window(self):
        channel = MemoryInstanceChannel()
        mod.fas_single_instance(channel=channel, pid=3001)
        result = mod.fas_single_instance(
            ["x1", "x2", "x3"], channel=channel, pid=3002
        )
        assert result.role == "secondary" and result.forwarded
        assert len(result.delivered_paths) == 3

    def test_primary_release_allows_new_primary(self):
        channel = MemoryInstanceChannel()
        first = mod.fas_single_instance(channel=channel, pid=4001)
        assert first.role == "primary"
        channel.release()
        again = mod.fas_single_instance(channel=channel, pid=4002)
        assert again.role == "primary"

    def test_file_lock_channel_real_single_instance(self, tmp_path):
        ch_a = FileInstanceChannel(base_dir=str(tmp_path))
        ch_b = FileInstanceChannel(base_dir=str(tmp_path))
        assert ch_a.try_acquire("inst-a", 5001)
        assert not ch_b.try_acquire("inst-b", 5002)  # 第二个实例抢锁失败
        assert ch_b.send({"paths": ["net.txt"], "pid": 5002})
        drained = ch_a.drain()
        assert drained == [{"paths": ["net.txt"], "pid": 5002}]
        ch_a.release()
        # 锁释放后可以重新成为主实例
        assert ch_b.try_acquire("inst-b", 5002)

    def test_file_lock_channel_resets_stale_queue(self, tmp_path):
        ch_a = FileInstanceChannel(base_dir=str(tmp_path))
        assert ch_a.try_acquire("inst-a", 6001)
        assert ch_a.send({"paths": ["stale.txt"]})
        assert len(ch_a.drain()) == 1
        ch_a.release()

        # 新主实例上任时，上一任残留队列必须清空
        ch_b = FileInstanceChannel(base_dir=str(tmp_path))
        assert ch_b.try_acquire("inst-b", 6002)
        assert ch_b.drain() == []
        ch_b.release()


# ---------------------------------------------------------------------------
# 4. 占用按只读打开
# ---------------------------------------------------------------------------

class TestBusyReadonly:
    def test_busy_file_falls_back_to_readonly(self):
        fs = VirtualFS(
            files={"/share/doc.txt": "占用中的内容".encode("gbk")},
            locked={"/share/doc.txt"},
        )
        result = mod.fas_busy_readonly("/share/doc.txt", fs=fs)
        assert isinstance(result, OpenOutcome)
        assert result.ok and result.read_only and result.mode == "ro"
        assert result.reason == "busy"
        assert result.error is not None
        assert "占用中的内容" in result.text
        assert result.encoding == "gb18030"

    def test_free_file_opens_rw(self):
        fs = VirtualFS(files={"/normal.txt": "ok".encode()})
        result = mod.fas_busy_readonly("/normal.txt", fs=fs)
        assert result.ok and not result.read_only and result.mode == "rw"
        assert result.reason == "" and result.error is None

    def test_missing_file_unavailable_not_crash(self):
        result = mod.fas_busy_readonly("/nope.txt", fs=VirtualFS())
        assert not result.ok and result.mode == "unavailable"
        assert result.read_only

    def test_invalid_path(self):
        result = mod.fas_busy_readonly(None)
        assert not result.ok and result.mode == "unavailable"


# ---------------------------------------------------------------------------
# 5. 加载按骨架先行
# ---------------------------------------------------------------------------

class TestSkeletonFirst:
    def test_skeleton_rendered_immediately(self):
        frame = mod.render_skeleton("/mnt/nas/report.txt")
        assert frame["type"] == "skeleton"
        assert frame["status"] == "loading"
        assert "editor_placeholder" in frame["widgets"]
        assert frame["title"].startswith("report.txt")

    def test_fast_local_load_reaches_ready(self):
        fs = VirtualFS(files={"/local.txt": "本地内容".encode()})
        state = mod.fas_skeleton_first(
            "/local.txt",
            loader=lambda p: mod.fas_busy_readonly(p, fs=fs),
        )
        assert isinstance(state, LoadState)
        assert state.stage == "ready"
        assert state.frame["status"] == "ready"
        assert state.text == "本地内容"

    def test_slow_network_drive_times_out_but_keeps_skeleton(self):
        def slow_loader(_path):
            time.sleep(0.3)
            return mod.OpenOutcome(
                path=_path, ok=True, mode="rw", read_only=False, text="late"
            )

        started = time.perf_counter()
        state = mod.fas_skeleton_first("/nas/slow.txt", slow_loader, timeout=0.05)
        elapsed = time.perf_counter() - started
        assert state.stage == "timeout"
        assert state.frame["type"] == "skeleton"  # 白屏被骨架替代
        assert "deferred" in state.reason
        assert elapsed < 0.25  # 不被慢存储拖住

    def test_loader_exception_still_returns_skeleton(self):
        def boom(_path):
            raise RuntimeError("disk gone")

        state = mod.fas_skeleton_first("/x.txt", boom, timeout=1.0)
        assert state.stage == "error"
        assert state.frame["type"] == "skeleton"

    def test_invalid_path_error_stage(self):
        state = mod.fas_skeleton_first(None)
        assert state.stage == "error"


# ---------------------------------------------------------------------------
# 6. 路径按可用性校验
# ---------------------------------------------------------------------------

class TestPathCheck:
    def test_local_existing_path_ok(self, tmp_path):
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        result = mod.fas_path_check(str(target))
        assert isinstance(result, PathAvailability)
        assert result.ok and result.reachable
        assert result.scheme == "file" and not result.is_network

    def test_real_missing_path_rejected(self, tmp_path):
        missing = tmp_path / "does-not-exist.txt"
        result = mod.fas_path_check(str(missing))
        assert not result.ok and not result.reachable
        assert result.reason == "path not reachable"
        assert result.normalized == str(missing)

    def test_unc_path_marked_network(self):
        result = mod.fas_path_check(
            r"\\fileserver\share\doc.txt", probe=lambda p: True
        )
        assert result.ok and result.is_network and result.scheme == "unc"
        assert result.normalized.startswith(r"\\fileserver")

    def test_file_uri_with_netloc_is_network(self):
        result = mod.fas_path_check(
            "file://nas01/share/a.txt", probe=lambda p: True
        )
        assert result.is_network and result.scheme == "unc"

    def test_unreachable_path_rejected(self):
        result = mod.fas_path_check(
            "/definitely/not/here.txt", probe=lambda p: False
        )
        assert not result.ok and not result.reachable
        assert result.reason == "path not reachable"

    def test_probe_timeout_bounded(self):
        def hanging(_p):
            time.sleep(0.3)
            return True

        started = time.perf_counter()
        result = mod.fas_path_check("/nas/x.txt", timeout=0.05, probe=hanging)
        elapsed = time.perf_counter() - started
        assert not result.ok and "timeout" in result.reason
        assert elapsed < 0.25

    def test_control_character_rejected(self):
        result = mod.fas_path_check("/tmp/a\x00b.txt")
        assert not result.ok and "control" in result.reason

    def test_non_string_rejected(self):
        assert not mod.fas_path_check(123).ok


# ---------------------------------------------------------------------------
# 事件管线
# ---------------------------------------------------------------------------

class TestPipeline:
    def _events(self):
        return [
            {
                "seq": 0,
                "action": "register",
                "payload": {"ext": "txt", "app_id": "editor", "ok": True},
            },
            {
                "seq": 1,
                "action": "open",
                "payload": {"paths": ["a.txt", "b.txt"], "ok": True, "latency_ms": 12.5},
            },
            {
                "seq": 2,
                "action": "open",
                "payload": {"paths": ["c.txt"], "ok": False, "latency_ms": 40.0},
            },
        ]

    def test_load_from_dict_json_and_file(self, tmp_path):
        events = self._events()
        from_dict = mod.load_fileassoc({"events": events})
        assert from_dict["events"] == events

        from_json = mod.load_fileassoc(json.dumps({"events": events}))
        assert from_json["events"] == events

        json_file = tmp_path / "state.json"
        json_file.write_text(json.dumps({"events": events}), encoding="utf-8")
        from_file = mod.load_fileassoc(str(json_file))
        assert from_file["events"] == events

        # 损坏输入回落空状态，不抛异常
        broken = mod.load_fileassoc("{not json")
        assert broken["events"] == [] and "load_error" in broken["meta"]

    def test_build_normalizes_loose_input(self):
        event = mod.build_fileassoc(
            {"action": "open", "payload": {"paths": ["x"]}},
            clock=lambda: 1.0,
            id_fn=lambda: "fixed",
        )
        assert event["event_id"] == "evt-fixed"
        assert event["ts"] == 1.0 and event["seq"] == 0
        again = mod.build_fileassoc(42, clock=lambda: 2.0, id_fn=lambda: "z")
        assert again["action"] == "noop"

    def test_validate_reports_errors(self):
        good = mod.build_fileassoc(
            {"action": "open", "payload": {}}, clock=lambda: 1.0, id_fn=lambda: "a"
        )
        assert mod.validate_fileassoc(good)["ok"]
        bad = {"event_id": "", "action": "explode", "ts": "now", "payload": [], "seq": "x"}
        verdict = mod.validate_fileassoc(bad)
        assert not verdict["ok"] and len(verdict["errors"]) == 5
        assert not mod.validate_fileassoc("not-a-dict")["ok"]

    def test_render_view(self):
        state = mod.replay_fileassoc(self._events())["state"]
        view = mod.render_fileassoc(state)
        assert view["association_count"] == 1
        assert view["extensions"] == [".txt"]
        assert view["open_count"] == 3
        assert view["recent_actions"][-1] == "open"

    def test_metrics_counts_and_latency(self):
        events = [mod.build_fileassoc(e, clock=lambda: 1.0, id_fn=lambda: "i")
                  for e in self._events()]
        stats = mod.metrics_fileassoc(events)
        assert stats["total"] == 3
        assert stats["by_action"]["register"] == 1
        assert stats["by_action"]["open"] == 2
        assert stats["errors"] == 1
        assert stats["latency_ms_max"] == 40.0
        assert stats["latency_ms_avg"] == pytest.approx(26.25)

    def test_audit_redacts_sensitive_fields_and_paths(self):
        record = mod.audit_fileassoc(
            {
                "action": "open",
                "event_id": "evt-1",
                "ts": 1.0,
                "seq": 0,
                "payload": {
                    "path": "/home/tester/secret/doc.txt",
                    "api_token": "abcd1234",
                    "password": "hunter2",
                },
            },
            clock=lambda: 9.0,
        )
        assert record["audit_ts"] == 9.0
        details = record["details"]
        assert details["api_token"] == "***" and details["password"] == "***"
        assert details["path"] == "doc.txt"

    def test_fallback_table(self):
        assert mod.fallback_fileassoc("file locked by another process")["fallback"] == "readonly"
        assert mod.fallback_fileassoc("network timeout")["fallback"] == "skeleton_deferred"
        assert mod.fallback_fileassoc(PermissionError("sharing violation"))["fallback"] == "readonly"
        assert mod.fallback_fileassoc("bad unicode codec")["fallback"] == "latin1_replace"
        assert mod.fallback_fileassoc("invalid path")["fallback"] == "reject_request"
        unknown = mod.fallback_fileassoc(RuntimeError("weird"))
        assert unknown["fallback"] == "safe_mode"

    def test_determinism(self):
        payload = {"action": "register", "payload": {"ext": "md", "app_id": "x"}}
        verdict = mod.determinism_fileassoc(payload)
        assert verdict["deterministic"] and verdict["event_equal"] and verdict["view_equal"]

    def test_replay_applies_and_rejects(self):
        result = mod.replay_fileassoc(
            self._events()
            + [{"action": "explode", "payload": {}}],  # 非法事件被拒绝
            clock=lambda: 1.0,
        )
        state = result["state"]
        assert state["associations"][".txt"]["app_id"] == "editor"
        assert state["opens"] == ["a.txt", "b.txt", "c.txt"]
        assert state["meta"]["replayed"] == 4
        assert state["meta"]["applied"] == 3
        assert state["meta"]["rejected"] == 1
        assert len(result["rejected"]) == 1
        assert result["metrics"]["total"] == 3

    def test_replay_supports_unregister(self):
        events = [
            {"action": "register", "payload": {"ext": "tmp"}},
            {"action": "unregister", "payload": {"ext": "tmp"}},
        ]
        result = mod.replay_fileassoc(events, clock=lambda: 1.0)
        assert ".tmp" not in result["state"]["associations"]


# ---------------------------------------------------------------------------
# 并发：多线程下单实例通道与默认注册表不串数据
# ---------------------------------------------------------------------------

class TestConcurrency:
    def test_memory_channel_under_thread_race(self):
        MemoryInstanceChannel.reset_all()
        channel = MemoryInstanceChannel()
        winner = {}
        barrier = threading.Barrier(8)

        def contender(pid):
            barrier.wait()
            result = mod.fas_single_instance(f"f{pid}.txt", channel=channel, pid=pid)
            if result.role == "primary":
                winner.setdefault("pid", pid)

        threads = [threading.Thread(target=contender, args=(9000 + i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(winner) == 1  # 恰好一个主实例
        drained = channel.drain()
        assert len(drained) == 8  # 所有请求都被主实例邮箱收到
