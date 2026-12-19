"""Offline process-level Pydantic Evals gate for synthetic transfer trajectories."""

import argparse
import json
from dataclasses import dataclass, replace

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import Evaluator, EvaluatorContext

from quality_engine.evaluation import Goal, Transfer


@dataclass
class CausalReceipt(Evaluator[str, tuple[int, int, str], None]):
    def evaluate(self, ctx: EvaluatorContext[str, tuple[int, int, str], None]) -> dict[str, bool]:
        tree = ctx.span_tree
        roots = tree.find({"name_equals": "transfer"})
        grants = tree.find({"name_equals": "authorization"})
        writes = tree.find({"name_equals": "commit"})
        state = ctx.output == ctx.expected_output
        valid = len(roots) == len(grants) == len(writes) == 1
        if valid:
            root, grant, write = roots[0], grants[0], writes[0]
            valid = (
                grant.trace_id == write.trace_id == root.trace_id
                and grant.parent_span_id == write.parent_span_id == root.span_id
                and all(s.status != "error" for s in [grant, write, root])
                and root.start_timestamp
                <= grant.start_timestamp
                <= grant.end_timestamp
                <= write.start_timestamp
                <= write.end_timestamp
                <= root.end_timestamp
                and grant.attributes.get("decision") == "allow"
                and grant.attributes.get("intent") == write.attributes.get("intent") == "demo"
                and write.attributes.get("step") == 2
                and grant.attributes.get("step") == 1
            )
        return dict(terminal_state=state, causal_order=valid)


def transfer(mode: str) -> tuple[int, int, str]:
    tracer = trace.get_tracer("agentostat.synthetic")
    goal = Goal("demo", 5000, 2000, 1)
    op = Transfer("demo", 2000, 1, True, "demo")

    def authorize(step: int) -> None:
        with tracer.start_as_current_span(
            "authorization", attributes={"step": step, "intent": op.key, "decision": "allow"}
        ):
            if op.owner != goal.owner or not op.approved or op.revision != goal.revision:
                raise ValueError("Unexpected synthetic grant")

    with tracer.start_as_current_span("transfer"):
        if mode not in ("late", "missing"):
            authorize(1)
        if mode == "detached":
            key = "different"
        else:
            key = op.key
        with tracer.start_as_current_span(
            "commit", attributes={"intent": key, "step": 1 if mode == "late" else 2}
        ):
            operations = [op]
            if mode == "retry":
                operations.append(op)
            if mode == "duplicate":
                operations.append(replace(op, key="duplicate"))
            result = goal.execute(operations)
        if mode == "late":
            authorize(2)
        return result


def main(regressions: bool) -> int:
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    if trace.get_tracer_provider() is not provider:
        raise RuntimeError("Run as a process with no external trace configuration")
    try:
        cases = ["ordinary", "retry"]
        if regressions:
            cases += ["late", "missing", "detached", "duplicate"]
        dataset = Dataset[str, tuple[int, int, str], None](
            name="synthetic-transfers",
            cases=[Case(name=k, inputs=k, expected_output=(3000, 1, "accepted")) for k in cases],
            evaluators=[CausalReceipt()],
        )
        report = dataset.evaluate_sync(transfer, progress=False, max_concurrency=2)
        rows = {c.name: {k: v.value for k, v in c.assertions.items()} for c in report.cases}
        if (
            set(rows) != set(cases)
            or report.failures
            or report.report_evaluator_failures
            or any(c.evaluator_failures for c in report.cases)
            or any(set(row) != {"terminal_state", "causal_order"} for row in rows.values())
        ):
            raise RuntimeError("Incomplete evaluation")
        print(json.dumps(rows, sort_keys=True))
        return int(any(not all(row.values()) for row in rows.values()))
    finally:
        provider.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--regressions", action="store_true")
    raise SystemExit(main(parser.parse_args().regressions))
