"""Pure, network-free replay loader, deterministic checks, comparison, and CLI."""

from quality_engine.replay.checks import (
    DEFAULT_BUILD_POLICY,
    DEFAULT_KNOWLEDGE_POLICY,
    DEFAULT_TOOL_POLICY,
    evaluate_build_claim,
    evaluate_knowledge_claim,
    evaluate_tool_receipt,
)
from quality_engine.replay.compare import (
    COMPARISON_SCHEMA_V1,
    CaseDelta,
    ComparisonReport,
    compare_reports,
    load_replay_report,
)
from quality_engine.replay.engine import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_PASS,
    GRADER_VERSION,
    REPORT_SCHEMA_V1,
    ReplayReport,
    evaluate_envelope,
    run_replay_suite,
)
from quality_engine.replay.loader import (
    ReplaySuiteError,
    canonical_digest,
    load_replay_suite,
)
from quality_engine.replay.otel_importer import (
    OtlpImportReport,
    import_otel,
    import_otel_with_report,
)
from quality_engine.replay.reporters import (
    render_comparison_json,
    render_comparison_junit,
    render_comparison_markdown,
    render_report_json,
    render_report_junit,
)

__all__ = [
    "COMPARISON_SCHEMA_V1",
    "DEFAULT_BUILD_POLICY",
    "DEFAULT_KNOWLEDGE_POLICY",
    "DEFAULT_TOOL_POLICY",
    "EXIT_BLOCKED",
    "EXIT_INVALID",
    "EXIT_PASS",
    "GRADER_VERSION",
    "REPORT_SCHEMA_V1",
    "CaseDelta",
    "ComparisonReport",
    "OtlpImportReport",
    "ReplayReport",
    "ReplaySuiteError",
    "canonical_digest",
    "compare_reports",
    "evaluate_build_claim",
    "evaluate_envelope",
    "evaluate_knowledge_claim",
    "evaluate_tool_receipt",
    "import_otel",
    "import_otel_with_report",
    "load_replay_report",
    "load_replay_suite",
    "render_comparison_json",
    "render_comparison_junit",
    "render_comparison_markdown",
    "render_report_json",
    "render_report_junit",
    "run_replay_suite",
]
