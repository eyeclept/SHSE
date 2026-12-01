"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    CrawlJob model. Tracks Huey task state for each crawl or reindex operation.
"""
# Imports
from datetime import datetime
from flask_app import db

# Globals

# Functions
class CrawlJob(db.Model):
    """
    Input: None
    Output: ORM model mapped to the crawl_jobs table
    Details:
        task_id is the Huey task ID, used to trace the job to its queue message.
        status mirrors Huey job states: queued, started, success, failure.
    """
    __tablename__ = "crawl_jobs"

    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(256), unique=True)
    target_id = db.Column(db.Integer, db.ForeignKey("crawler_targets.id"))
    kind = db.Column(db.String(32), default="crawl")  # crawl | vectorize
    status = db.Column(db.String(64), default="queued")
    progress = db.Column(db.Integer, default=0)
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime)
    message = db.Column(db.Text)


if __name__ == "__main__":
    pass
