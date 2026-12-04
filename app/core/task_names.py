"""
app/core/task_names.py
----------------------
Celery task names shared by the API (which enqueues by name) and the worker (which registers
them). Keeping them here means the API never imports worker code.
"""

INGESTION_TASK = "loanlens.ingestion.process_submission"  # M04, P1-05
ANALYSIS_TASK = "loanlens.workflow.run_analysis"  # M12 (P1-11)
RESUME_ANALYSIS_TASK = "loanlens.workflow.resume_analysis"  # M12 (P1-11), enqueued by M13
WEBHOOK_TASK = "loanlens.webhooks.deliver"  # M13 (P1-12)
