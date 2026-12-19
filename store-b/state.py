"""Server-side Judge's Challenge toggle state and locked patch allowlist for Store B."""

from threading import RLock
from typing import Optional
from pydantic import BaseModel

PATCH_ALLOWLIST: tuple[str, str, str] = (
    "templates/cart.html",
    "templates/checkout.html",
    "static/store.js",
)


class ToggleState(BaseModel):
    basket_sneaking: bool = True
    drip_pricing: bool = True
    false_urgency: bool = True


class ToggleUpdate(BaseModel):
    basket_sneaking: Optional[bool] = None
    drip_pricing: Optional[bool] = None
    false_urgency: Optional[bool] = None


class StoreStateManager:
    def __init__(self) -> None:
        self._lock = RLock()
        self._state = ToggleState()

    def get_toggles(self) -> ToggleState:
        with self._lock:
            return self._state.model_copy()

    def update_toggles(self, update: ToggleUpdate) -> ToggleState:
        with self._lock:
            data = self._state.model_dump()
            for field_name, value in update.model_dump(exclude_none=True).items():
                data[field_name] = value
            self._state = ToggleState(**data)
            return self._state.model_copy()


store_state = StoreStateManager()
