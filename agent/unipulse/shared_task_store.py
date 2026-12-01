"""Compatibility import; direct database mode has been retired for formal integration."""
from backend_task_store import BackendTaskStore, create_task_store

SharedTaskStore = BackendTaskStore
