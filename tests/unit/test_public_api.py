"""Tests for the friendly ALB 0.4 package root."""

import ALB


def test_package_root_exports_only_friendly_api():
    assert ALB.__version__ == "0.4.8"
    assert set(ALB.__all__) == {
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
        "EllipseTrajectory",
        "EquilibriumOptions",
        "EquilibriumSolver",
        "HistoryPolicy",
        "OperationCancelled",
        "OutputCapturePolicy",
        "RotorBearingSimulation",
        "SCHEMA_VERSION",
        "SimulationConfig",
        "SimulationError",
        "SimulationResult",
        "TimeStepAdjustedWarning",
        "UnitSystem",
        "__version__",
        "bearing_from_file",
        "build_bearing",
        "build_simulation",
        "run_simulation_batch",
        "get_configuration_schema",
        "load_bearing_config",
        "load_simulation_config",
        "read_configuration_document",
        "simulation_from_file",
    }
    assert ALB.SCHEMA_VERSION == "0.4.0"
    for removed_name in ("ALB", "Signal", "ALBBuilder", "RsRotorBearingCouple"):
        assert not hasattr(ALB, removed_name)
