"""HTTP errors for the menu API. They subclass HTTPException, so FastAPI renders them as-is."""

from typing import Any, Dict, List, Sequence

from fastapi import HTTPException


class MenuNotFound(HTTPException):
    def __init__(self, detail: str):
        super().__init__(status_code=404, detail=detail)


class MenuBadRequest(HTTPException):
    def __init__(self, detail: str):
        super().__init__(status_code=400, detail=detail)


class MenuConflict(HTTPException):
    """409. ``extra`` fields (e.g. current_version, category_id) are added next to ``detail``."""

    def __init__(self, message: str, **extra: Any):
        super().__init__(status_code=409, detail={"message": message, **extra})


class MenuValidationError(HTTPException):
    """422 in FastAPI's own shape: a list of {loc, msg, type}."""

    def __init__(self, errors: List[Dict[str, Any]]):
        super().__init__(status_code=422, detail=errors)
        self.errors = errors


class ErrorCollector:
    """Collects every problem in a payload so the client sees them all at once."""

    def __init__(self, root: Sequence[Any] = ("data",)):
        self.root = list(root)
        self.errors: List[Dict[str, Any]] = []

    def add(self, loc: Sequence[Any], msg: str) -> None:
        self.errors.append({"loc": [*self.root, *loc], "msg": msg, "type": "menu_validation"})

    def raise_if_any(self) -> None:
        if self.errors:
            raise MenuValidationError(self.errors)

    def __bool__(self) -> bool:
        return bool(self.errors)
