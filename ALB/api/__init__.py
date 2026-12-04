"""User-facing ALB 0.4 facade."""

from .analysis import (
    BearingAnalysis,
    EllipseTrajectory,
    EquilibriumOptions,
    EquilibriumSolver,
)
from .bearing import Bearing, bearing_from_file, build_bearing
from .config import BearingConfig, SCHEMA_VERSION, load_bearing_config
from .schema import get_configuration_schema, read_configuration_document
from .capture import OutputCapturePolicy
from .errors import (
    ALBError,
    BuildError,
    CalculationError,
    ConfigurationError,
    CouplingIterationWarning,
    OperationCancelled,
    SimulationError,
    TimeStepAdjustedWarning,
)
from .results import AnalysisResult, BearingResult, SimulationResult
from .simulation import (
    BearingMount,
    HistoryPolicy,
    RotorBearingSimulation,
    SimulationConfig,
    build_simulation,
    run_simulation_batch,
    load_simulation_config,
    simulation_from_file,
)


__all__ = [
    "ALBError",
    "AnalysisResult",
    "Bearing",
    "BearingAnalysis",
    "BearingConfig",
    "BearingMount",
    "BearingResult",
    "BuildError",
    "CalculationError",
    "ConfigurationError",
    "CouplingIterationWarning",
    "OperationCancelled",
    "OutputCapturePolicy",
    "EllipseTrajectory",
    "EquilibriumOptions",
    "EquilibriumSolver",
    "HistoryPolicy",
    "RotorBearingSimulation",
    "SCHEMA_VERSION",
    "SimulationError",
    "SimulationConfig",
    "SimulationResult",
    "TimeStepAdjustedWarning",
    "bearing_from_file",
    "build_bearing",
    "build_simulation",
    "run_simulation_batch",
    "load_bearing_config",
    "load_simulation_config",
    "get_configuration_schema",
    "read_configuration_document",
    "simulation_from_file",
]
