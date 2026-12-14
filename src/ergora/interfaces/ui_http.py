"""Read-only HTTP routes exposing Ergora brand and keybindings."""

from __future__ import annotations

from fastapi import APIRouter

from ergora.interfaces.brand import brand_payload
from ergora.interfaces.keybindings import keybindings_payload
from ergora.storage.state import State


def build_ui_router(state: State) -> APIRouter:
    """Build read-only UI metadata routes consumed by the Obsidian Dark Web console."""
    router = APIRouter()

    @router.get("/api/ui/brand")
    def ui_brand():
        return brand_payload()

    @router.get("/api/ui/keybindings")
    def ui_keybindings():
        return keybindings_payload(state.root)

    return router
