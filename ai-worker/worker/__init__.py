"""ViralFlow standalone AI worker runtime package (VF-041).

Intentionally lazy: importing ``worker`` never opens database connections,
never loads backend HTTP/auth settings, and never imports FastAPI or Uvicorn.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
