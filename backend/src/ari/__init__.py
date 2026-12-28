"""Autonomous Regional Intelligence (ARI) System.

ARI learns about unknown regions from the data sources the application gives
it (videos, OpenStreetMap, elevation, weather, traffic). It ships with none:
learning from an enabled source without one raises `SourceUnavailableError`.

Converts observations into statistical environmental models, never memorizing
individual frames or locations. Enables PyRoboSimulator to generate
realistic scenarios for any region, improving over time.

Example:
    >>> from src.ari import ARIOrchestrator, ARIConfig
    >>> engine = ARIDiscoveryEngine({DiscoverySource.ELEVATION_DATA: my_elevation_lookup})
    >>> ari = ARIOrchestrator(my_config, discovery_engine=engine)
    >>> if ari.needs_learning("Leh", "India"):
    ...     knowledge = ari.learn_region("Leh", "India", (34.16, 77.58))
    >>> ari.save_knowledge("regions.json")
"""

from src.ari.ari_discovery import (
    ARIDiscoveryEngine,
    DiscoveredAsset,
    DiscoveryQuery,
    DiscoverySource,
    LearningPhase,
    SourceUnavailableError,
)
from src.ari.ari_orchestrator import ARIConfig, ARIOrchestrator
from src.ari.regional_knowledge import (
    EnvironmentType,
    InfrastructureCharacteristics,
    KnowledgeStore,
    PedestrianCharacteristics,
    RegionalKnowledge,
    RoadCharacteristics,
    RoadType,
    TerrainCharacteristics,
    VehicleDistribution,
    VehicleType,
    WeatherCharacteristics,
)

__all__ = [
    # Discovery
    "ARIDiscoveryEngine",
    "DiscoveryQuery",
    "DiscoveredAsset",
    "DiscoverySource",
    "LearningPhase",
    "SourceUnavailableError",
    # Orchestrator
    "ARIOrchestrator",
    "ARIConfig",
    # Knowledge Models
    "RegionalKnowledge",
    "KnowledgeStore",
    "RoadCharacteristics",
    "VehicleDistribution",
    "PedestrianCharacteristics",
    "TerrainCharacteristics",
    "InfrastructureCharacteristics",
    "WeatherCharacteristics",
    # Enums
    "EnvironmentType",
    "RoadType",
    "VehicleType",
]

__version__ = "0.8.0"
