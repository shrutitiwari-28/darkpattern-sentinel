"""Server-side Judge's Challenge toggle state and locked patch allowlist for Store A."""

from threading import RLock
from typing import Optional
from pydantic import BaseModel

# Locked allowlist: ONLY these 3 files inside store-service may ever be patched in sandbox
PATCH_ALLOWLIST: tuple[str, str, str] = (
    "templates/cart.html",
    "templates/checkout.html",
    "static/store.js",
)


class ToggleState(BaseModel):
    """Live server-side dark-pattern toggles for Judge's Challenge."""

    basket_sneaking: bool = True
    drip_pricing: bool = True
    false_urgency: bool = True


class ToggleUpdate(BaseModel):
    """Partial or full update payload for POST /admin/toggles."""

    basket_sneaking: Optional[bool] = None
    drip_pricing: Optional[bool] = None
    false_urgency: Optional[bool] = None


class StoreStateManager:
    """Thread-safe container for Store A dark-pattern toggles."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._state = ToggleState(
            basket_sneaking=True,
            drip_pricing=True,
            false_urgency=True,
        )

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

    def reset(self) -> ToggleState:
        with self._lock:
            self._state = ToggleState()
            return self._state.model_copy()


store_state = StoreStateManager()
