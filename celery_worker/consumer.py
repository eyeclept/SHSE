"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Huey consumer entry point. Imports the task modules so their decorators
    register before the consumer starts dequeuing. Task modules import
    celery_worker.app.huey, so registering from app.py itself would be
    circular.
"""
# Imports
from celery_worker.app import huey
from celery_worker.tasks import caption, harvest, index, vectorize  # noqa: F401

# Re-export for huey_consumer.
__all__ = ["huey"]
