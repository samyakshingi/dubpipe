import os
import sys
import asyncio
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

sys.path.append(os.getcwd())
os.environ["TESTING"] = "true"
os.environ["TUNNEL_URL"] = "https://test-tunnel.trycloudflare.com"

from database.models import Base, Job, Post, Analytics, JobStatus, MediaType
from database.session import engine, SessionLocal
from publishers.cloudflare_bridge import get_public_url
from publishers.instagram import InstagramPublisher
from scheduler.analytics_scraper import run_analytics_scraper_async

async def run_tests():
    print("==================================================")
    print("Running FlowRelay OS v2.0 - Phase 4 Verification")
    print("==================================================")

    # 1. Reset test database
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    print("[1/5] Test database initialized.")

    # --- TEST A: Cloudflare URL Translation ---
    print("\n[TEST A] Cloudflare URL Translation...")
    local_path = os.path.abspath("downloads/sample_image.jpg")
    public_url = get_public_url(local_path)
    print(f"  Local path: {local_path}")
    print(f"  Public URL: {public_url}")
    assert public_url == "https://test-tunnel.trycloudflare.com/downloads/sample_image.jpg"
    print("  [OK] Cloudflare URL Translation Passed!")

    # Setup dummy asset files
    test_dir = os.path.abspath("downloads")
    os.makedirs(test_dir, exist_ok=True)
    f1 = os.path.join(test_dir, "img1.jpg")
    f2 = os.path.join(test_dir, "img2.jpg")
    f3 = os.path.join(test_dir, "img3.jpg")
    for p in [f1, f2, f3]:
        with open(p, "w") as f:
            f.write("dummy media")

    publisher = InstagramPublisher(ig_user_id="12345", access_token="mock_token")

    # --- TEST B: Single Image Container Creation & Publish ---
    print("\n[TEST B] Single Image Container Creation & Publish...")
    with SessionLocal() as db:
        job = Job(source_platform="TEST", status=JobStatus.APPROVED)
        db.add(job)
        db.flush()
        post = Post(job_id=job.job_id, media_type=MediaType.SINGLE_IMAGE, asset_paths=[f1], cjp_caption="Test Single Image")
        db.add(post)
        db.commit()

        # Mock requests.post for Single Image
        with patch("requests.post") as mock_post:
            mock_post.return_value.json.return_value = {"id": "container_single_100"}
            container_id = await publisher.create_container(post)
            print(f"  Single Image Container ID: {container_id}")
            assert container_id == "container_single_100"

        with patch("requests.post") as mock_pub:
            mock_pub.return_value.json.return_value = {"id": "ext_media_200"}
            ext_id = await publisher.publish(container_id)
            post.external_post_id = ext_id
            job.status = JobStatus.PUBLISHED
            db.commit()
            print(f"  Published External Post ID: {ext_id}")
            assert ext_id == "ext_media_200"
    print("  [OK] Single Image Container & Publish Passed!")

    # --- TEST C: Reel Polling Loop ---
    print("\n[TEST C] Reel Non-Blocking Polling Loop...")
    with SessionLocal() as db:
        job = Job(source_platform="TEST", status=JobStatus.APPROVED)
        db.add(job)
        db.flush()
        post = Post(job_id=job.job_id, media_type=MediaType.REEL, asset_paths=[f1], cjp_caption="Test Reel")
        db.add(post)
        db.commit()

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            mock_post.return_value.json.return_value = {"id": "container_reel_300"}
            # Return IN_PROGRESS once then FINISHED
            mock_get.side_effect = [
                MagicMock(json=lambda: {"status_code": "IN_PROGRESS"}),
                MagicMock(json=lambda: {"status_code": "FINISHED"})
            ]

            # Fast polling for test
            with patch("asyncio.sleep", return_value=None):
                container_id = await publisher.create_container(post)
                print(f"  Reel Container ID after status polling: {container_id}")
                assert container_id == "container_reel_300"
    print("  [OK] Reel Non-Blocking Polling Loop Passed!")

    # --- TEST D: Carousel Item Stitching ---
    print("\n[TEST D] Carousel Item Stitching & Container Creation...")
    with SessionLocal() as db:
        job = Job(source_platform="TEST", status=JobStatus.APPROVED)
        db.add(job)
        db.flush()
        post = Post(job_id=job.job_id, media_type=MediaType.CAROUSEL, asset_paths=[f1, f2, f3], cjp_caption="Test Carousel")
        db.add(post)
        db.commit()

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            mock_post.side_effect = [
                MagicMock(json=lambda: {"id": "item_1"}),
                MagicMock(json=lambda: {"id": "item_2"}),
                MagicMock(json=lambda: {"id": "item_3"}),
                MagicMock(json=lambda: {"id": "container_carousel_parent_400"})
            ]
            mock_get.return_value.json.return_value = {"status_code": "FINISHED"}

            with patch("asyncio.sleep", return_value=None):
                container_id = await publisher.create_container(post)
                print(f"  Stitched Parent Carousel Container ID: {container_id}")
                assert container_id == "container_carousel_parent_400"
                # Verify 4 requests made (3 items + 1 parent)
                assert mock_post.call_count == 4
    print("  [OK] Carousel Item Stitching Passed!")

    # --- TEST E: Meta Insights Analytics Scraper ---
    print("\n[TEST E] Meta Insights Analytics Scraper...")
    with SessionLocal() as db:
        post = db.query(Post).filter_by(media_type=MediaType.SINGLE_IMAGE).first()
        mock_analytics_payload = {
            "data": [
                {"name": "impressions", "values": [{"value": 1500}]},
                {"name": "reach", "values": [{"value": 1200}]},
                {"name": "likes", "values": [{"value": 150}]},
                {"name": "comments", "values": [{"value": 12}]},
                {"name": "shares", "values": [{"value": 5}]},
                {"name": "saved", "values": [{"value": 20}]},
                {"name": "video_views", "values": [{"value": 850}]}
            ]
        }

        with patch("requests.get") as mock_get:
            mock_get.return_value.json.return_value = mock_analytics_payload
            scraped_count = await run_analytics_scraper_async(db, publisher)
            print(f"  Analytics updated for {scraped_count} published posts.")
            assert scraped_count >= 1

            analytics_rec = db.query(Analytics).filter_by(post_id=post.post_id).first()
            assert analytics_rec is not None
            print(f"  Scraped Analytics — Impressions: {analytics_rec.impressions}, Reach: {analytics_rec.reach}, Likes: {analytics_rec.likes}, Saves: {analytics_rec.saves}")
            assert analytics_rec.impressions == 1500
            assert analytics_rec.reach == 1200
            assert analytics_rec.likes == 150
            assert analytics_rec.saves == 20
    print("  [OK] Meta Insights Analytics Scraper Passed!")

    print("\n==================================================")
    print("ALL PHASE 4 VERIFICATION TESTS PASSED SUCCESSFULLY!")
    print("==================================================")

if __name__ == "__main__":
    asyncio.run(run_tests())
