"""Tool exposing HouseholdPartnerLoop and HouseholdVault to Pipecat agents."""

from typing import Any, Dict, Optional


class HouseholdPartnerTool:
    """Provides access to partner digests, household file catalog, and capability observation."""

    def __init__(self):
        self.name = "household_partner"
        self.description = (
            "Query the Household Partner digest, search the single-copy HouseholdVault, "
            "or inspect passive ambient observations and tool proposals."
        )

    def get_digest(self) -> Dict[str, Any]:
        from pipecatapp.household_partner import HouseholdPartnerLoop

        return HouseholdPartnerLoop().build_digest(include_observation=False)

    def query_vault(self, search_text: str = "", category: Optional[str] = None) -> list:
        from pipecatapp.household_vault import HouseholdVault

        vault = HouseholdVault()
        try:
            return vault.query(search_text=search_text, category=category)
        finally:
            vault.close()
