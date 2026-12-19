"""
Desks: saved boards of an admin's files and the steps taken with them. spec.py says what a desk holds; store.py keeps
them. The Desk section of /admin draws them and does the work (frontend/src/admin/desk/): this package only remembers.
"""

from .spec import DeskSpec
from .store import Desks

__all__ = ["DeskSpec", "Desks"]
