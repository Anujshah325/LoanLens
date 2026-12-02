"""
app/core/task_names.py
----------------------
Celery task names shared by the API (which enqueues by name) and the worker (which registers
them). Keeping them here means the API never imports worker code.
"""

INGESTION_TASK = "loanlens.ingestion.process_submission"  # M04, P1-05
ANALYSIS_TASK = "loanlens.workflow.run_analysis"  # M12, implemented in P1-11
