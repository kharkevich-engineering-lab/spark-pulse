"""Engine plugins and the engine registry.

Engines are not routed through ``spark_pulse.tools`` because there is nothing
to simulate: rendering is pure, and the registry falls back to bundled specs
whenever the network is unavailable or simulation mode is on.
"""

from spark_pulse.engines.base import (
    MAX_CLUSTER_NODES,
    Engine,
    EngineCapabilities,
    EngineContainer,
    EngineError,
    EngineMultiNode,
    EnginePorts,
    EngineRuntime,
    EngineSpec,
    EngineVerification,
    LaunchScript,
    NodeInfo,
    Topology,
)
from spark_pulse.engines.llama_cpp import LlamaCppEngine
from spark_pulse.engines.registry import (
    ENGINE_CLASSES,
    RENDERERS,
    EngineNotFound,
    EngineRegistry,
    get_registry,
    reset_registry,
)
from spark_pulse.engines.sglang import SglangEngine
from spark_pulse.engines.solo import (
    AtlasEngine,
    GenericEngine,
    ModularMaxEngine,
    SoloEngine,
    TrtllmEngine,
)
from spark_pulse.engines.tensorfold import TensorfoldEngine
from spark_pulse.engines.vllm import VllmEngine

__all__ = [
    "ENGINE_CLASSES",
    "RENDERERS",
    "MAX_CLUSTER_NODES",
    "AtlasEngine",
    "Engine",
    "EngineCapabilities",
    "EngineContainer",
    "EngineError",
    "GenericEngine",
    "EngineMultiNode",
    "EngineNotFound",
    "EnginePorts",
    "EngineRegistry",
    "EngineRuntime",
    "EngineSpec",
    "EngineVerification",
    "LaunchScript",
    "LlamaCppEngine",
    "ModularMaxEngine",
    "NodeInfo",
    "SglangEngine",
    "SoloEngine",
    "TensorfoldEngine",
    "Topology",
    "TrtllmEngine",
    "VllmEngine",
    "get_registry",
    "reset_registry",
]
