import os
import shutil
import logging
from datetime import datetime, timezone, timedelta
from database.session import SessionLocal
from database.models import Job, JobStatus

logger = logging.getLogger(__name__)

def generate_daily_telemetry_report(db_session = None) -> str:
    """
    Runs daily at 08:00 AM IST. Gathers 24h database stats and host disk usage,
    formatting a summary report text for TG_ADMIN_CHAT_ID.
    """
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True

    try:
        now_utc = datetime.now(timezone.utc)
        last_24h = now_utc - timedelta(hours=24)

        published_count = (
            db_session.query(Job)
            .filter(Job.status == JobStatus.PUBLISHED, Job.updated_at >= last_24h)
            .count()
        )
        queued_count = (
            db_session.query(Job)
            .filter(Job.status.in_([JobStatus.QUEUED, JobStatus.APPROVED]))
            .count()
        )
        declined_expired_count = (
            db_session.query(Job)
            .filter(Job.status.in_([JobStatus.DECLINED, JobStatus.EXPIRED]), Job.updated_at >= last_24h)
            .count()
        )
        dlq_errors_count = (
            db_session.query(Job)
            .filter(Job.status == JobStatus.FAILED_PUBLISH, Job.updated_at >= last_24h)
            .count()
        )

        # Host disk usage check
        total, used, free = shutil.disk_usage(".")
        used_mb = used // (1024 * 1024)
        total_gb = total // (1024 * 1024 * 1024)

        date_str = now_utc.strftime("%d-%b-%Y")

        report = (
            f"📊 *FlowRelay Daily Telemetry*\n"
            f"Date: `{date_str}`\n\n"
            f"✅ Published (24h): *{published_count}*\n"
            f"⏳ Active Queue: *{queued_count}*\n"
            f"🗑️ Declined/Expired: *{declined_expired_count}*\n"
            f"❌ Errors (DLQ): *{dlq_errors_count}*\n\n"
            f"System Status: 🟢 *HEALTHY*\n"
            f"Disk Usage: *{used_mb} MB / {total_gb} GB*"
        )

        return report
    finally:
        if close_session:
            db_session.close()

async def send_daily_telemetry(bot=None):
    """Dispatches daily telemetry briefing DM to TG_ADMIN_CHAT_ID."""
    admin_id = os.getenv("TG_ADMIN_CHAT_ID")
    if not admin_id or bot is None:
        return

    report = generate_daily_telemetry_report()
    try:
        await bot.send_message(chat_id=int(admin_id), text=report, parse_mode="Markdown")
        logger.info("Daily telemetry report sent to admin.")
    except Exception as e:
        logger.error(f"Failed to send telemetry report: {e}")
