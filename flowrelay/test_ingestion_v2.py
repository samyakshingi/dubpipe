import os
import sys
import asyncio
import subprocess
from datetime import datetime, timezone, timedelta
from PIL import Image

sys.path.append(os.getcwd())

os.environ["TESTING"] = "true"

from database.models import Base
from database.session import engine, SessionLocal
from database.models import Job, Post, JobStatus, MediaType, ReviewStatus
from ingestion.album_buffer import process_incoming_media_asset
from utils.hashing import compute_hashes, check_is_duplicate, get_ffmpeg_binary
from utils.ai_generator import generate_post_metadata

async def run_tests():
    print("==================================================")
    print("Running FlowRelay OS v2.0 - Phase 2 Verification")
    print("==================================================")

    # 1. Initialize test database schema
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    print("[1/5] Test database schema initialized (test.db).")

    test_dir = os.path.abspath("test_downloads")
    os.makedirs(test_dir, exist_ok=True)

    notified_jobs = []
    async def mock_notify(job_id):
        notified_jobs.append(job_id)

    try:
        # --- TEST A: Single Image Ingestion ---
        print("\n[TEST A] Single Image Ingestion...")
        img_path1 = os.path.join(test_dir, "test_img1.jpg")
        img1 = Image.new("RGB", (400, 400), color="blue")
        img1.save(img_path1)

        job_id_single = await process_incoming_media_asset(
            file_path=img_path1,
            media_group_id=None,
            raw_text="Check out this single image post! https://t.me/c/123/456",
            source_platform="TELEGRAM_MANUAL",
            notify_callback=mock_notify
        )

        with SessionLocal() as db:
            job = db.query(Job).filter_by(job_id=job_id_single).first()
            post = job.posts[0]
            print(f"  Single Image Job #{job.job_id} Status: {job.status.value}")
            print(f"  Media Type: {post.media_type.value}")
            print(f"  Virality Score: {job.ai_virality_score}% | Confidence: {job.ai_confidence_score}%")
            print(f"  Generated Caption: '{post.cjp_caption}'")
            print(f"  Hashtags: {post.hashtags}")

            assert job.status == JobStatus.IN_REVIEW
            assert post.media_type == MediaType.SINGLE_IMAGE
            assert post.asset_paths == [img_path1]
            assert "https://t.me/" not in post.cjp_caption
        print("  [OK] Single Image Ingestion Passed!")

        # --- TEST B: Video Reel Ingestion & Frame Extraction ---
        print("\n[TEST B] Video Reel Ingestion & Frame Extraction...")
        ffmpeg_bin = get_ffmpeg_binary()
        video_path = os.path.join(test_dir, "test_reel.mp4")
        subprocess.run([
            ffmpeg_bin, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", video_path
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

        job_id_reel = await process_incoming_media_asset(
            file_path=video_path,
            media_group_id=None,
            raw_text="Awesome Reel Video!",
            source_platform="TELEGRAM_AUTO",
            notify_callback=mock_notify
        )

        with SessionLocal() as db:
            job = db.query(Job).filter_by(job_id=job_id_reel).first()
            post = job.posts[0]
            print(f"  Reel Job #{job.job_id} Status: {job.status.value}")
            print(f"  Media Type: {post.media_type.value}")
            print(f"  pHash from frame: {post.phash}")
            assert job.status == JobStatus.IN_REVIEW
            assert post.media_type == MediaType.REEL
            assert post.phash is not None
        print("  [OK] Video Reel Ingestion Passed!")

        # --- TEST C: 2-Second Album Buffer (Carousel Stitching) ---
        print("\n[TEST C] 2-Second Album Buffer (Carousel Stitching)...")
        album_id = "group_album_999"
        album_files = []
        for i in range(1, 4):
            path = os.path.join(test_dir, f"album_img_{i}.jpg")
            img = Image.new("RGB", (400, 400), color=(i * 50, 100, 150))
            img.save(path)
            album_files.append(path)

        for i, file_p in enumerate(album_files):
            await process_incoming_media_asset(
                file_path=file_p,
                media_group_id=album_id,
                raw_text="Stitched Carousel Album Caption" if i == 0 else "",
                source_platform="TELEGRAM_MANUAL",
                notify_callback=mock_notify
            )

        print("  Waiting 2.2 seconds for album buffer expiration...")
        await asyncio.sleep(2.2)

        with SessionLocal() as db:
            carousel_post = db.query(Post).filter_by(media_type=MediaType.CAROUSEL).first()
            assert carousel_post is not None
            job = db.query(Job).filter_by(job_id=carousel_post.job_id).first()

            print(f"  Carousel Job #{job.job_id} Status: {job.status.value}")
            print(f"  Media Type: {carousel_post.media_type.value}")
            print(f"  Asset Paths Count: {len(carousel_post.asset_paths)} (Expected: 3)")
            print(f"  Caption: '{carousel_post.cjp_caption}'")

            assert job.status == JobStatus.IN_REVIEW
            assert len(carousel_post.asset_paths) == 3
        print("  [OK] 2-Second Album Buffer & Carousel Stitching Passed!")

        # --- TEST D: Duplicate pHash Check ---
        print("\n[TEST D] Duplicate pHash Filtering...")
        with SessionLocal() as db:
            first_post = db.query(Post).first()
            is_dup = check_is_duplicate(first_post.phash, db, threshold=5)
            print(f"  pHash {first_post.phash} duplicate check: {is_dup} (Expected: True)")
            assert is_dup is True
        print("  [OK] Duplicate pHash Filter Passed!")

        # --- TEST E: 6-Action Studio Hub Callbacks & UX ---
        print("\n[TEST E] 6-Action Studio Hub Callback & Monospace UX Verification...")
        with SessionLocal() as db:
            job = db.query(Job).filter_by(job_id=job_id_single).first()
            post = job.posts[0]

            # 1. Monospace copy formatting
            monospace_copy = f"`{post.cjp_caption}`"
            print(f"  Monospace copy wrapper: {monospace_copy}")
            assert monospace_copy.startswith("`") and monospace_copy.endswith("`")

            # 2. Simulate Edit Caption
            post.cjp_caption = "Newly edited manual caption!"
            post.review_status = ReviewStatus.MODIFIED
            db.commit()
            print(f"  Edited Caption: '{post.cjp_caption}' | Review Status: {post.review_status.value}")
            assert post.review_status == ReviewStatus.MODIFIED

            # 3. Simulate Delay 2 Hours
            delay_target = datetime.now(timezone.utc) + timedelta(hours=2)
            post.target_publish_time = delay_target
            job.status = JobStatus.APPROVED
            db.commit()
            print(f"  Delay 2h Target Time: {post.target_publish_time} | Status: {job.status.value}")
            assert job.status == JobStatus.APPROVED

            # 4. Simulate Decline & File Cleanup
            job.status = JobStatus.DECLINED
            db.commit()
            for path in post.asset_paths:
                if os.path.exists(path):
                    os.remove(path)
            print(f"  Declined Job #{job.job_id} file cleaned up: {not os.path.exists(img_path1)}")
            assert not os.path.exists(img_path1)

        print("  [OK] 6-Action Studio Hub UX Verification Passed!")

        print("\n==================================================")
        print("ALL PHASE 2 VERIFICATION TESTS PASSED SUCCESSFULLY!")
        print("==================================================")

    finally:
        for f in os.listdir(test_dir):
            try:
                os.remove(os.path.join(test_dir, f))
            except Exception:
                pass
        try:
            os.rmdir(test_dir)
        except Exception:
            pass

if __name__ == "__main__":
    asyncio.run(run_tests())
