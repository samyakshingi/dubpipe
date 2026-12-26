"""Unit, error-classification, pause/resume, and multi-worker concurrency tests for rotator."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf
from typer.testing import CliRunner

from dubpipe.api_key_rotator import (
    CallSuccess,
    CyclicKeyRotator,
    GeminiErrorClassifier,
    KeyLease,
    ProviderCallError,
    RotatorDB,
    discover_provider_keys,
    next_pacific_midnight_utc,
    resolve_secret_from_env,
)
from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.exceptions import AllKeysExhaustedError, NonRetryablePayloadError
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    VoiceRef,
    load_manifest,
    save_manifest,
)
from dubpipe.pipeline.orchestrator import PipelineOrchestrator
from dubpipe.pipeline.s6_synthesize import run_synthesize
from dubpipe.providers.registry import ProviderRegistry
from dubpipe.providers.tts import GEMINI_TTS_DESCRIPTOR
from dubpipe.providers.tts.clip_utils import write_meta_atomic
from dubpipe.utils.paths import get_repo_root

runner = CliRunner()


class _FakeClock:
    def __init__(self, start: dt.datetime | None = None) -> None:
        self.now = start or dt.datetime(2026, 12, 22, 10, 0, 0, tzinfo=dt.UTC)

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + dt.timedelta(seconds=seconds)


def _make_rotator(
    tmp_path: Path,
    secrets: dict[str, str],
    *,
    quota_groups: dict[str, str] | None = None,
    clock: _FakeClock | None = None,
    max_inline_wait_seconds: int = 90,
    key_lease_ttl_seconds: int = 180,
    sleep_fn: Any = None,
) -> CyclicKeyRotator:
    clk = clock or _FakeClock()
    rot = CyclicKeyRotator(
        tmp_path / "rotator.db",
        max_inline_wait_seconds=max_inline_wait_seconds,
        key_lease_ttl_seconds=key_lease_ttl_seconds,
        secret_resolver=lambda alias: secrets.get(alias),
        clock=clk,
        sleep_fn=sleep_fn or (lambda _s: None),
    )
    rot.sync_provider_keys("gemini", env=secrets, quota_groups=quota_groups)
    return rot


def _write_wav(path: Path, dur_sec: float = 1.0, sr: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sf.write(str(path), 0.4 * np.sin(2.0 * np.pi * 220.0 * t), sr, subtype="PCM_24")


def test_env_discovery_fingerprint_sync_and_no_secret_in_db(tmp_path: Path) -> None:
    env = {
        "GEMINI_API_KEY": "SECRET_SINGLE_AAA",
        "GEMINI_API_KEY_1": "SECRET_INDEXED_BBB",
        "GEMINI_API_KEY_2": "SECRET_SINGLE_AAA",  # duplicate value should dedupe
        "GEMINI_API_KEYS": "SECRET_LIST_CCC,SECRET_INDEXED_BBB",
        "GEMINI_QUOTA_GROUPS": "GEMINI_API_KEY=proj1,GEMINI_API_KEY_1=proj2",
    }
    specs = discover_provider_keys("gemini", env=env)
    assert [s.key_alias for s in specs] == [
        "GEMINI_API_KEY",
        "GEMINI_API_KEY_1",
        "GEMINI_API_KEYS[0]",
    ]
    assert specs[0].quota_group == "proj1"
    assert specs[1].quota_group == "proj2"
    assert resolve_secret_from_env("GEMINI_API_KEYS[0]", env=env) == "SECRET_LIST_CCC"

    db_path = tmp_path / "rotator.db"
    db = RotatorDB(db_path)
    db.sync_keys(specs)
    raw_db_bytes = db_path.read_bytes()
    for secret in ("SECRET_SINGLE_AAA", "SECRET_INDEXED_BBB", "SECRET_LIST_CCC"):
        assert secret.encode("utf-8") not in raw_db_bytes

    # Mark key 1 INVALID, then re-sync same fingerprint -> health MUST be preserved
    lease = db.acquire_lease(provider="gemini", model_name="m1", worker_id="w1")
    assert lease is not None
    db.record_key_global_status(
        lease=lease,
        new_status="INVALID",
        outcome="AUTH_INVALID",
        job_id="j1",
        http_status=401,
        error_code="401",
        error_detail="revoked",
        latency_ms=10,
    )
    db.release_lease(lease.lease_id)
    db.sync_keys(specs)
    snap = db.get_status_snapshot()
    statuses = {k["key_alias"]: k["status"] for k in snap.keys}
    assert statuses[lease.key_alias] == "INVALID"

    # Replace secret under same alias -> resets cleanly to ACTIVE
    env_rotated = dict(env)
    env_rotated["GEMINI_API_KEY"] = "BRAND_NEW_SECRET_ZZZ"
    db.sync_keys(discover_provider_keys("gemini", env=env_rotated))
    statuses2 = {k["key_alias"]: k["status"] for k in db.get_status_snapshot().keys}
    assert statuses2["GEMINI_API_KEY"] == "ACTIVE"


def test_multithread_and_multiprocess_leasing_and_expired_reap(tmp_path: Path) -> None:
    secrets = {f"GEMINI_API_KEY_{i}": f"KEY_{i}" for i in range(1, 5)}
    clk = _FakeClock()
    rot = _make_rotator(tmp_path, secrets, clock=clk, key_lease_ttl_seconds=10)

    # 1. Expired lease from a crashed worker is auto-reaped on pre-lease sweep
    stale_lease = rot.try_acquire_lease("gemini", "m1", worker_id="dead_worker")
    assert stale_lease is not None
    clk.advance(15)
    fresh_lease = rot.try_acquire_lease("gemini", "m1", worker_id="alive_worker")
    assert fresh_lease is not None
    assert len(rot.db.get_status_snapshot(now=clk()).active_leases) == 1
    rot.release_lease(fresh_lease.lease_id)

    # 2. Concurrent multi-thread leasing distributes across distinct keys (0 SQLITE_BUSY)
    barrier = threading.Barrier(4)
    acquired: list[KeyLease] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def _thread_worker(idx: int) -> None:
        try:
            barrier.wait()
            lease = rot.try_acquire_lease("gemini", "m1", worker_id=f"thr_{idx}")
            if lease is None:
                raise AssertionError("Expected lease")
            time.sleep(0.05)
            with lock:
                acquired.append(lease)
            rot.release_lease(lease.lease_id)
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_thread_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len({x.key_id for x in acquired}) == 4
    assert rot.db.get_status_snapshot().active_leases == []

    # 3. True multi-process SQLite WAL contention test (4 separate OS processes)
    worker_code = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            "from dubpipe.api_key_rotator.db import RotatorDB",
            "db = RotatorDB(Path(sys.argv[1]))",
            "wid = sys.argv[2]",
            "for _ in range(10):",
            "    l = db.acquire_lease(provider='gemini', model_name='m1', worker_id=wid)",
            "    assert l is not None",
            "    db.record_success(lease=l, job_id=wid, http_status=200, "
            "latency_ms=5, tokens_used=10)",
            "    db.release_lease(l.lease_id)",
        ]
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(tmp_path / "rotator.db"), f"proc_{i}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    for p in procs:
        _, stderr = p.communicate(timeout=30)
        assert p.returncode == 0, f"Subprocess failed: {stderr}"

    snap = rot.db.get_status_snapshot(now=clk())
    total_reqs = sum(q["requests_today"] for q in snap.quotas if q["model_name"] == "m1")
    assert total_reqs == 40
    assert snap.active_leases == []


def test_per_model_isolation_quota_groups_and_global_disables(tmp_path: Path) -> None:
    secrets = {
        "GEMINI_API_KEY_1": "K1",
        "GEMINI_API_KEY_2": "K2",
        "GEMINI_API_KEY_3": "K3",
    }
    clk = _FakeClock()
    rot = _make_rotator(
        tmp_path,
        secrets,
        quota_groups={"GEMINI_API_KEY_1": "proj_a", "GEMINI_API_KEY_2": "proj_a"},
        clock=clk,
    )

    # Exhaust proj_a on model_a via K1 -> K2 (same quota_group) must ALSO be blocked on model_a,
    # leaving only K3 eligible on model_a — while K1 STILL works on model_b!
    daily_body = json.dumps(
        {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": (
                    "You exceeded your current quota, please check your plan and billing details. "
                    "Quota exceeded for metric: generate_content_free_tier_requests, limit: 10, "
                    "description: requests per day limit exceeded. Please retry in 4h."
                ),
            }
        }
    )

    def _fn_group(api_key: str, model_name: str, _lease: KeyLease) -> CallSuccess:
        if api_key in ("K1", "K2") and model_name == "model_a":
            raise ProviderCallError("429", status_code=429, body_text=daily_body)
        return CallSuccess(value=f"{api_key}:{model_name}")

    res = rot.execute(provider="gemini", model_pool=["model_a"], job_id="j1", fn=_fn_group)
    assert res.value == "K3:model_a"
    # Verify K1 & K2 are EXHAUSTED on model_a (NOT BILLING_EXHAUSTED!)
    snap = rot.db.get_status_snapshot(now=clk())
    assert all(k["status"] == "ACTIVE" for k in snap.keys)
    q_map = {(q["key_alias"], q["model_name"]): q["status"] for q in snap.quotas}
    assert q_map[("GEMINI_API_KEY_1", "model_a")] == "EXHAUSTED"
    assert q_map[("GEMINI_API_KEY_2", "model_a")] == "EXHAUSTED"

    # K1 must still be usable on model_b!
    l_b = rot.try_acquire_lease("gemini", "model_b", worker_id="w_b")
    assert l_b is not None and l_b.key_alias == "GEMINI_API_KEY_1"
    rot.release_lease(l_b.lease_id)

    # 402 billing error disables K1 globally across all models
    def _fn_402(api_key: str, model_name: str, _lease: KeyLease) -> CallSuccess:
        if api_key == "K1":
            raise ProviderCallError("Payment required", status_code=402)
        return CallSuccess(value=api_key)

    res2 = rot.execute(provider="gemini", model_pool=["model_402"], job_id="j2", fn=_fn_402)
    assert res2.value in ("K2", "K3")
    k_statuses = {k["key_alias"]: k["status"] for k in rot.db.get_status_snapshot(now=clk()).keys}
    assert k_statuses["GEMINI_API_KEY_1"] == "BILLING_EXHAUSTED"

    # 401/403 disables K2 globally as INVALID
    def _fn_401(api_key: str, model_name: str, _lease: KeyLease) -> CallSuccess:
        if api_key == "K2":
            raise ProviderCallError("Unauthorized", status_code=401)
        return CallSuccess(value=api_key)

    res3 = rot.execute(provider="gemini", model_pool=["model_401"], job_id="j3", fn=_fn_401)
    assert res3.value == "K3"
    k_statuses = {k["key_alias"]: k["status"] for k in rot.db.get_status_snapshot(now=clk()).keys}
    assert k_statuses["GEMINI_API_KEY_2"] == "INVALID"


def test_classifier_rules_cooldown_recovery_transient_and_400(tmp_path: Path) -> None:
    cls = GeminiErrorClassifier()
    now = dt.datetime(2026, 12, 22, 10, 0, 0, tzinfo=dt.UTC)

    # Midnight Pacific in December (PST = UTC-8) -> 2026-12-23T08:00:00Z
    reset_utc = next_pacific_midnight_utc(now)
    assert reset_utc == dt.datetime(2026, 12, 23, 8, 0, 0, tzinfo=dt.UTC)

    # Gemini 400 INVALID_ARGUMENT with API key not valid -> AUTH_INVALID
    bad_key = ProviderCallError(
        "400",
        status_code=400,
        body_text=json.dumps({"error": {"code": 400, "message": "API key not valid."}}),
    )
    assert cls.classify(bad_key, model_name="m", now=now).category == "AUTH_INVALID"

    # Regular 400 payload/safety error -> NON_RETRYABLE_PAYLOAD (no key penalty / no rotation)
    secrets = {"GEMINI_API_KEY_1": "K1", "GEMINI_API_KEY_2": "K2"}
    clk = _FakeClock(now)
    sleeps: list[float] = []
    rot = _make_rotator(tmp_path, secrets, clock=clk, sleep_fn=sleeps.append)

    calls_400: list[str] = []

    def _fn_400(api_key: str, _m: str, _l: KeyLease) -> Any:
        calls_400.append(api_key)
        raise ProviderCallError("Bad prompt", status_code=400, body_text='{"error":{"code":400}}')

    with pytest.raises(NonRetryablePayloadError):
        rot.execute(provider="gemini", model_pool=["m1"], job_id="j400", fn=_fn_400)
    assert len(calls_400) == 1
    assert all(k["status"] == "ACTIVE" for k in rot.db.get_status_snapshot().keys)

    # 503 transient retries max 2 attempts on same key, then rotates without disabling key
    calls_503: list[str] = []

    def _fn_503(api_key: str, _m: str, _l: KeyLease) -> CallSuccess:
        calls_503.append(api_key)
        if api_key == "K1":
            raise ProviderCallError("Service unavailable", status_code=503)
        return CallSuccess(value="ok_from_k2")

    res = rot.execute(provider="gemini", model_pool=["m503"], job_id="j503", fn=_fn_503)
    assert res.value == "ok_from_k2"
    assert calls_503 == ["K1", "K1", "K2"]
    assert all(k["status"] == "ACTIVE" for k in rot.db.get_status_snapshot().keys)

    # 429 RPM burst cooldown -> rotates immediately, then auto-recovers after Retry-After
    def _fn_rpm(api_key: str, _m: str, _l: KeyLease) -> CallSuccess:
        if api_key == "K1":
            raise ProviderCallError(
                "RPM", status_code=429, headers={"retry-after": "20"}, body_text="rate limit"
            )
        return CallSuccess(value=api_key)

    res_rpm = rot.execute(provider="gemini", model_pool=["m2"], job_id="jrpm", fn=_fn_rpm)
    assert res_rpm.value == "K2"
    clk.advance(25)
    l_rec = rot.try_acquire_lease("gemini", "m2", worker_id="w_rec")
    assert l_rec is not None and l_rec.key_alias == "GEMINI_API_KEY_1"
    rot.release_lease(l_rec.lease_id)

    # Daily exhaustion resets counters to 0 after Pacific midnight UTC
    l_d = rot.try_acquire_lease("gemini", "m3", worker_id="w_d")
    assert l_d is not None
    rot.db.record_quota_block(
        lease=l_d,
        scope="m3",
        new_status="EXHAUSTED",
        outcome="DAILY_EXHAUSTED",
        job_id="jd",
        http_status=429,
        error_code="429_DAILY",
        error_detail="rpd",
        latency_ms=10,
        daily_reset_at=next_pacific_midnight_utc(clk()),
        now=clk(),
    )
    rot.release_lease(l_d.lease_id)
    clk.advance(24 * 3600)
    l_after = rot.try_acquire_lease("gemini", "m3", worker_id="w_after")
    assert l_after is not None
    q_row = [
        q
        for q in rot.db.get_status_snapshot().quotas
        if q["key_alias"] == l_d.key_alias and q["model_name"] == "m3"
    ][0]
    assert q_row["status"] == "ACTIVE"
    assert q_row["requests_today"] == 0
    assert q_row["consecutive_errors"] == 0
    rot.release_lease(l_after.lease_id)


def test_model_pool_fallback_inline_wait_and_paused_no_keys_resume(tmp_path: Path) -> None:
    clk = _FakeClock()
    sleeps: list[float] = []
    rot = _make_rotator(
        tmp_path,
        {"GEMINI_API_KEY_1": "K1"},
        clock=clk,
        max_inline_wait_seconds=90,
        sleep_fn=sleeps.append,
    )

    # Model pool fallback: model_a exhausted -> model_b succeeds
    def _fn_pool(_k: str, model_name: str, _l: KeyLease) -> CallSuccess:
        if model_name == "model_a":
            raise ProviderCallError("429", status_code=429, body_text="requests per day exceeded")
        return CallSuccess(value=f"served_by_{model_name}")

    res = rot.execute(
        provider="gemini",
        model_pool=["model_a", "model_b"],
        job_id="jpool",
        fn=_fn_pool,
    )
    assert res.value == "served_by_model_b"
    assert res.fallback_model_used is True

    # Short cooldown <= max_inline_wait_seconds waits inline and retries once
    attempts = 0

    def _fn_wait(_k: str, _m: str, _l: KeyLease) -> CallSuccess:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ProviderCallError("429", status_code=429, headers={"retry-after": "15"})
        return CallSuccess(value="recovered_inline")

    def _advancing_sleep(sec: float) -> None:
        sleeps.append(sec)
        clk.advance(sec)

    rot._sleep_fn = _advancing_sleep
    res_wait = rot.execute(provider="gemini", model_pool=["model_c"], job_id="jw", fn=_fn_wait)
    assert res_wait.value == "recovered_inline"
    assert attempts == 2
    assert any(s >= 15.0 for s in sleeps)

    # PAUSED_NO_KEYS end-to-end checkpoint & resume in Stage 6 (expressive_gemini.yaml: no fallback)
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    assert cfg.tts.fallback_provider is None
    job_dir = tmp_path / "job_pause"
    _write_wav(job_dir / "work" / "voice_ref.wav", dur_sec=1.5)
    manifest = JobManifest(
        job_id="job_pause",
        input_video="reel.mp4",
        consent_confirmed=True,
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Ref sentence.",
            start_ms=0,
            end_ms=1500,
            duration_ms=1500,
        ),
        segments=[
            Segment(id=1, start_ms=0, end_ms=2000, source_text="One.", target_text="एक लाइन।"),
            Segment(id=2, start_ms=2800, end_ms=4800, source_text="Two.", target_text="दो लाइन।"),
        ],
    )
    for st in ("ingest", "separate", "transcribe", "ref_clip", "translate"):
        manifest.stage_status[st] = "completed"
    for seg in manifest.segments:
        seg.status.translation = "completed"
    save_manifest(manifest, job_dir / "manifest.json")

    calls_seen: list[str] = []
    fail_second = True

    class _PausingGeminiTTS:
        descriptor = GEMINI_TTS_DESCRIPTOR

        def prepare_voice(self, *_args: Any) -> str:
            return "gemini_preset_charon"

        def synthesize_segment(
            self,
            text: str,
            voice_id: str,
            language: str,
            out_wav: Path,
            workspace_dir: Path,
            acting: Any = None,
            segment_id: int = 1,
            cache_hash: str | None = None,
            job_id: str | None = None,
            checkpoint_cb: Any = None,
        ) -> int:
            nonlocal fail_second
            calls_seen.append(text)
            if segment_id == 2 and fail_second:
                err = AllKeysExhaustedError(
                    "All keys daily exhausted",
                    provider="gemini",
                    model_pool=["gemini-2.5-flash-preview-tts"],
                    earliest_recovery="2026-12-23T08:00:00+00:00",
                    last_key_id=1,
                )
                if checkpoint_cb is not None:
                    checkpoint_cb(err, 1, "2026-12-23T08:00:00+00:00")
                raise err
            _write_wav(out_wav, dur_sec=1.0)
            write_meta_atomic(
                out_wav.with_suffix(".meta.json"),
                {
                    "segment_id": segment_id,
                    "cache_hash": cache_hash,
                    "sample_rate": 24000,
                    "raw_duration_ms": 1000,
                },
            )
            return 1000

    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: _PausingGeminiTTS())

    # Use segment_mode via paragraph_max_gap_ms=500 (gap is 800 ms, so two single calls!)
    orch = PipelineOrchestrator(
        cfg,
        stage_handlers={
            "ingest": lambda *_: None,
            "separate": lambda *_: None,
            "transcribe": lambda *_: None,
            "ref_clip": lambda *_: None,
            "translate": lambda *_: None,
            "synthesize": lambda m, d: run_synthesize(m, d, cfg, registry=reg),
            "align": lambda *_: None,
            "mix_remux": lambda *_: None,
        },
    )
    with pytest.raises(AllKeysExhaustedError):
        orch.run(manifest, job_dir, stop_after="synthesize")

    paused = load_manifest(job_dir / "manifest.json")
    assert paused.stage_status["synthesize"] == "paused_no_keys"
    assert paused.pause_state is not None
    assert paused.pause_state.paused_stage == "synthesize"
    assert paused.pause_state.next_retry_at == "2026-12-23T08:00:00+00:00"
    assert paused.segments[0].status.tts == "completed"
    assert paused.segments[1].status.tts != "completed"
    ctx = json.loads(paused.pause_state.context_json or "{}")
    assert ctx["completed_segment_ids"] == [1]
    assert ctx["pending_segment_ids"] == [2]

    # Resume once keys recover: seg 1 is skipped cleanly; only seg 2 runs!
    fail_second = False
    calls_seen.clear()
    orch.run(paused, job_dir, stop_after="synthesize")
    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.stage_status["synthesize"] == "completed"
    assert reloaded.pause_state is None
    assert calls_seen == ["दो लाइन।"]


def test_keys_cli_status_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "CLI_SECRET_NEVER_PRINT_9876"
    monkeypatch.setenv("GEMINI_API_KEY_1", secret)
    db_path = tmp_path / "cli_rotator.db"
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        f"rotator:\n  db_path: {db_path.as_posix()}\n",
        encoding="utf-8",
    )

    res_status = runner.invoke(
        app,
        ["keys", "status", "--config", str(cfg_path)],
        env={"COLUMNS": "160"},
    )
    assert res_status.exit_code == 0
    assert "GEMINI_API_KEY_1" in res_status.output
    assert secret not in res_status.output

    # Mark INVALID then reset via CLI
    db = RotatorDB(db_path)
    lease = db.acquire_lease(provider="gemini", model_name="m1", worker_id="w1")
    assert lease is not None
    db.record_key_global_status(
        lease=lease,
        new_status="INVALID",
        outcome="AUTH_INVALID",
        job_id="j1",
        http_status=401,
        error_code="401",
        error_detail="bad",
        latency_ms=5,
    )
    db.release_lease(lease.lease_id)

    res_reset = runner.invoke(app, ["keys", "reset", lease.key_alias, "--config", str(cfg_path)])
    assert res_reset.exit_code == 0
    statuses = {k["key_alias"]: k["status"] for k in db.get_status_snapshot().keys}
    assert statuses[lease.key_alias] == "ACTIVE"


def test_primary_model_gets_extra_transient_retry_patience(tmp_path: Path) -> None:
    db_path = tmp_path / "rotator_patience.db"
    clk = _FakeClock()
    sleeps: list[float] = []
    rot = CyclicKeyRotator(
        db_path,
        secret_resolver={"GEMINI_API_KEY_1": "K1"}.get,
        clock=clk,
        sleep_fn=sleeps.append,
        transient_max_attempts=2,
        primary_transient_max_attempts=3,
    )
    rot.sync_provider_keys("gemini", env={"GEMINI_API_KEY_1": "K1"})
    seen: list[str] = []

    def _always_503(_k: str, model_name: str, _l: KeyLease) -> CallSuccess:
        seen.append(model_name)
        if model_name == "primary-m" and seen.count("primary-m") < 3:
            raise ProviderCallError("503 spike", status_code=503)
        if model_name == "primary-m":
            return CallSuccess(value="recovered_on_primary")
        raise AssertionError("Should have succeeded on primary model before stepping down")

    res = rot.execute(
        provider="gemini",
        model_pool=["primary-m", "fallback-m"],
        job_id="j_patience",
        fn=_always_503,
    )
    assert res.value == "recovered_on_primary"
    assert res.fallback_model_used is False
    assert seen == ["primary-m", "primary-m", "primary-m"]

    # When primary fails all 3 attempts, fallback model uses transient_max_attempts=2.
    seen2: list[str] = []

    def _step_to_secondary(_k: str, model_name: str, _l: KeyLease) -> CallSuccess:
        seen2.append(model_name)
        if model_name == "primary-m":
            raise ProviderCallError("503 spike", status_code=503)
        if seen2.count("fallback-m") < 2:
            raise ProviderCallError("503 spike", status_code=503)
        return CallSuccess(value="ok_secondary")

    res2 = rot.execute(
        provider="gemini",
        model_pool=["primary-m", "fallback-m"],
        job_id="j_step",
        fn=_step_to_secondary,
    )
    assert res2.value == "ok_secondary"
    assert res2.fallback_model_used is True
    assert seen2 == ["primary-m", "primary-m", "primary-m", "fallback-m", "fallback-m"]


def test_404_model_unavailable_rotates_immediately_per_model(tmp_path: Path) -> None:
    secrets = {"GEMINI_API_KEY_1": "K1", "GEMINI_API_KEY_2": "K2"}
    clk = _FakeClock()
    rot = _make_rotator(tmp_path, secrets, clock=clk, sleep_fn=lambda _s: None)
    calls: list[tuple[str, str]] = []

    def _fn(api_key: str, model_name: str, _l: KeyLease) -> CallSuccess:
        calls.append((api_key, model_name))
        if api_key == "K1" and model_name == "gemini-2.5-flash":
            raise ProviderCallError("404 not found", status_code=404, body_text="model not found")
        return CallSuccess(value=f"{api_key}:{model_name}")

    res = rot.execute(provider="gemini", model_pool=["gemini-2.5-flash"], job_id="j404", fn=_fn)
    assert res.value == "K2:gemini-2.5-flash"
    # K1 was tried ONCE (not retried 3x as transient!)
    assert calls == [("K1", "gemini-2.5-flash"), ("K2", "gemini-2.5-flash")]
    # K1 stays ACTIVE globally and can still serve another model
    l_other = rot.try_acquire_lease("gemini", "gemini-3.8-flash-tts", worker_id="w_other")
    assert l_other is not None and l_other.key_alias == "GEMINI_API_KEY_1"
    rot.release_lease(l_other.lease_id)


def test_model_transient_circuit_breaker_steps_down_after_three_fails(tmp_path: Path) -> None:
    secrets = {f"GEMINI_API_KEY_{i}": f"K{i}" for i in range(1, 4)}
    clk = _FakeClock()
    rot = CyclicKeyRotator(
        tmp_path / "rot_cb.db",
        secret_resolver=secrets.get,
        clock=clk,
        sleep_fn=lambda _s: None,
        transient_max_attempts=2,
        primary_transient_max_attempts=2,
    )
    rot.sync_provider_keys("gemini", env=secrets)
    calls: list[str] = []

    def _fn(_k: str, model_name: str, _l: KeyLease) -> CallSuccess:
        calls.append(model_name)
        if model_name == "down-m":
            raise ProviderCallError("503 outage", status_code=503)
        return CallSuccess(value="ok_fallback")

    res = rot.execute(
        provider="gemini",
        model_pool=["down-m", "healthy-m"],
        job_id="j_cb",
        fn=_fn,
    )
    assert res.value == "ok_fallback"
    assert res.fallback_model_used is True
    # Stopped after 3 transient errors instead of grinding through all 3 keys x 2 = 6 calls
    assert calls.count("down-m") == 3
    assert calls[-1] == "healthy-m"
