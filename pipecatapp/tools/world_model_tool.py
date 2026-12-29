"""Tool for querying the cluster and environment World Model."""

from typing import Any, Optional


class WorldModelTool:
    """Provides access to live environment, occupant, compute, and service state."""

    def __init__(self, world_model: Optional[Any] = None):
        self.name = "world_model"
        self.description = (
            "Query the cluster World Model for current rooms/locations, occupants, "
            "devices, cluster compute resources, and service health."
        )
        self._world_model = world_model

    def _get_world_model(self) -> Any:
        if self._world_model is not None:
            return self._world_model
        import os
        if os.getenv("WORLD_MODEL_MODE", "distributed").lower() != "local":
            from pipecatapp.mqtt_world_model_client import MQTTWorldModelClient

            self._world_model = MQTTWorldModelClient()
        else:
            from pipecatapp.local_world_model import LocalWorldModel

            self._world_model = LocalWorldModel()
        return self._world_model

    def get_summary(self, refresh: bool = True) -> str:
        """Returns a concise summary of the current world model state."""
        wm = self._get_world_model()
        if refresh and hasattr(wm, "refresh_state"):
            wm.refresh_state()
        if hasattr(wm, "get_context_summary"):
            return wm.get_context_summary()
        return str(wm.get_state())

    def get_state(self, refresh: bool = True) -> dict:
        """Returns the structured world model state dictionary."""
        wm = self._get_world_model()
        if refresh and hasattr(wm, "refresh_state"):
            wm.refresh_state()
        return wm.get_state()
