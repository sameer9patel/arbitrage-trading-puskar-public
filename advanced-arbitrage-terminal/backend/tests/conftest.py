"""Keep test runs from creating a local SQLite file in the repo root.

The FastAPI lifespan builds the repository from AAT_DATABASE_URL at
startup; point it at a throwaway temp file before app modules import.
"""
import os
import tempfile

_db = os.path.join(tempfile.mkdtemp(prefix="aat-tests-"), "aat_test.db")
os.environ.setdefault("AAT_DATABASE_URL", f"sqlite:///{_db}")
os.environ.setdefault("AAT_ENV", "development")
