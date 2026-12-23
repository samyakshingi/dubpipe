import os
import sys
import asyncio
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

sys.path.append(os.getcwd())
os.environ["TESTING"] = "true"

from database.models import Base, Job, Post, JobStatus, MediaType, ReviewStatus
from database.session import engine, SessionLocal
from config.settings import IST_TIMEZONE
from scheduler.cron_engine import is_within_ist_window, is_pacing_cooldown_clear, get_next_approved_job
from scheduler.watchdog import run_auto_expirer, run_garbage_collector, handle_job_failure
from scheduler.telemetry import generate_daily_telemetry_report

def run_tests():
    print("==================================================")
    print("Running FlowRelay OS v2.0 - Phase 3 Verification")
    print("==================================================")

    # Reset test database
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    print("[1/6] Test database schema initialized.")

    # --- TEST A: IST Window Gating ---
    print("\n[TEST A] IST Window Gating...")
    # 09:00:00 IST Morning Slot
    dt_morning = datetime(2026, 8, 4, 3, 30, 0, tzinfo=timezone.utc) # 09:00 IST
    assert is_within_ist_window(dt_morning) is True
    print("  09:00 IST Morning Slot: True (Expected: True)")

    # 20:00:00 IST Evening Slot
    dt_evening = datetime(2026, 8, 4, 14, 30, 0, tzinfo=timezone.utc) # 20:00 IST
    assert is_within_ist_window(dt_evening) is True
    print("  20:00 IST Evening Slot: True (Expected: True)")

    # 14:00:00 IST Afternoon (Outside slot)
    dt_afternoon = datetime(2026, 8, 4, 8, 30, 0, tzinfo=timezone.utc) # 14:00 IST
    assert is_within_ist_window(dt_afternoon) is False
    print("  14:00 IST Afternoon Slot: False (Expected: False)")
    print("  [OK] IST Window Gating Passed!")

    # --- TEST B: 60-Minute Chrono-Pacing Gate ---
    print("\n[TEST B] 60-Minute Chrono-Pacing Gate...")
    now_utc = datetime.now(timezone.utc)
    with SessionLocal() as db:
        # Create published job 30 mins ago
        pub_job = Job(
            source_platform="TEST",
            status=JobStatus.PUBLISHED,
            updated_at=now_utc - timedelta(minutes=30)
        )
        db.add(pub_job)
        db.commit()

        # Cooldown should be active (False)
        cooldown_30m = is_pacing_cooldown_clear(db_session=db)
        print(f"  Last published 30m ago: {cooldown_30m} (Expected: False)")
        assert cooldown_30m is False

        # Update last published time to 75 mins ago
        pub_job.updated_at = now_utc - timedelta(minutes=75)
        db.commit()

        cooldown_75m = is_pacing_cooldown_clear(db_session=db)
        print(f"  Last published 75m ago: {cooldown_75m} (Expected: True)")
        assert cooldown_75m is True
    print("  [OK] 60-Minute Chrono-Pacing Gate Passed!")

    # --- TEST C: Delay Overrides & FIFO Selection ---
    print("\n[TEST C] Delay Overrides & FIFO Selection...")
    with SessionLocal() as db:
        # Delayed job
        job_delayed = Job(source_platform="TEST", status=JobStatus.APPROVED, created_at=now_utc - timedelta(minutes=20))
        db.add(job_delayed)
        db.flush()
        post_delayed = Post(
            job_id=job_delayed.job_id,
            media_type=MediaType.SINGLE_IMAGE,
            asset_paths=["dummy.jpg"],
            target_publish_time=now_utc + timedelta(hours=2)
        )
        db.add(post_delayed)

        # Immediate APPROVED job
        job_ready = Job(source_platform="TEST", status=JobStatus.APPROVED, created_at=now_utc - timedelta(minutes=10))
        db.add(job_ready)
        db.flush()
        post_ready = Post(
            job_id=job_ready.job_id,
            media_type=MediaType.SINGLE_IMAGE,
            asset_paths=["dummy2.jpg"]
        )
        db.add(post_ready)
        db.commit()

        next_job = get_next_approved_job(db)
        print(f"  Selected Job ID: #{next_job.job_id} (Expected: #{job_ready.job_id})")
        assert next_job.job_id == job_ready.job_id
    print("  [OK] Delay Overrides & FIFO Selection Passed!")

    # --- TEST D: 6-Hour Auto-Expirer ---
    print("\n[TEST D] 6-Hour Auto-Expirer...")
    test_dir = os.path.abspath("test_downloads_exp")
    os.makedirs(test_dir, exist_ok=True)
    dummy_file = os.path.join(test_dir, "exp_file.jpg")
    with open(dummy_file, "w") as f:
        f.write("test media")

    with SessionLocal() as db:
        stale_job = Job(
            source_platform="TEST",
            status=JobStatus.IN_REVIEW,
            created_at=now_utc - timedelta(hours=7)
        )
        db.add(stale_job)
        db.flush()
        stale_post = Post(
            job_id=stale_job.job_id,
            media_type=MediaType.SINGLE_IMAGE,
            asset_paths=[dummy_file]
        )
        db.add(stale_post)
        db.commit()

        expired_count = run_auto_expirer(db)
        db.refresh(stale_job)
        print(f"  Expired jobs count: {expired_count} | Job Status: {stale_job.status.value}")
        print(f"  Dummy file cleaned up: {not os.path.exists(dummy_file)}")

        assert stale_job.status == JobStatus.EXPIRED
        assert not os.path.exists(dummy_file)

    if os.path.exists(test_dir):
        try:
            os.rmdir(test_dir)
        except Exception:
            pass
    print("  [OK] 6-Hour Auto-Expirer Passed!")

    # --- TEST E: DLQ Retry & Backoff Logic ---
    print("\n[TEST E] DLQ Retry & Exponential Backoff Logic...")
    with SessionLocal() as db:
        failed_job = Job(source_platform="TEST", status=JobStatus.APPROVED)
        db.add(failed_job)
        db.commit()

        # Retry 1
        handle_job_failure(failed_job.job_id, "Attempt 1 Exception", db)
        db.refresh(failed_job)
        print(f"  Retry 1 Status: {failed_job.status.value} (Count: {failed_job.retry_count})")
        assert failed_job.status == JobStatus.APPROVED

        # Retry 2
        handle_job_failure(failed_job.job_id, "Attempt 2 Exception", db)
        db.refresh(failed_job)
        print(f"  Retry 2 Status: {failed_job.status.value} (Count: {failed_job.retry_count})")
        assert failed_job.status == JobStatus.APPROVED

        # Retry 3 -> DLQ
        handle_job_failure(failed_job.job_id, "Attempt 3 Fatal Meta API Failure", db)
        db.refresh(failed_job)
        print(f"  Retry 3 DLQ Status: {failed_job.status.value} (Count: {failed_job.retry_count})")
        print(f"  Error Log: '{failed_job.error_log}'")
        assert failed_job.status == JobStatus.FAILED_PUBLISH
        assert "Attempt 3 Fatal Meta API Failure" in failed_job.error_log
    print("  [OK] DLQ Retry & Backoff Logic Passed!")

    # --- TEST F: Daily Telemetry Report ---
    print("\n[TEST F] Daily Telemetry Report Generation...")
    with SessionLocal() as db:
        report_text = generate_daily_telemetry_report(db)
        print("  Telemetry Report Preview:\n")
        for line in report_text.split("\n"):
            safe_line = line.encode("ascii", "ignore").decode("ascii")
            print(f"    {safe_line}")
        assert "FlowRelay Daily Telemetry" in report_text
        assert "System Status" in report_text
    print("  [OK] Daily Telemetry Report Generation Passed!")

    print("\n==================================================")
    print("ALL PHASE 3 VERIFICATION TESTS PASSED SUCCESSFULLY!")
    print("==================================================")

if __name__ == "__main__":
    run_tests()
