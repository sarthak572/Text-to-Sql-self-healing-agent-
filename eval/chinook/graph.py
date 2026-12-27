"""The real agent graph with the repair limit as a parameter, for the Chinook eval.

backend/graph/build.py fixes the limit at MAX_REPAIR_ATTEMPTS. The eval also needs 0
(the "no repair" setup), so this rebuilds the same wiring from the same nodes. Every
node is the real one, unchanged, so the eval measures the agent as it is.
"""

from langgraph.graph import END, START, StateGraph

from backend.graph.nodes import (
    MAX_REPAIR_ATTEMPTS,
    diagnose_error,
    execute_sql,
    generate_sql,
    make_verify_result,
    repair_sql,
    respond,
    retrieve_schema,
    understand,
    validate,
)
from backend.graph.state import SQLAgentState


def build_graph(max_repairs: int = MAX_REPAIR_ATTEMPTS):
    """The real graph's wiring, with the repair limit as a parameter (0 = no repair)."""

    def route_after_check(state: SQLAgentState) -> str:
        if not state["errors"]:
            return "ok"
        if state["attempts"] >= max_repairs:
            return "give_up"
        return "repair"

    def route_after_verify(state: SQLAgentState) -> str:
        return "repair" if state["errors"] else "ok"

    builder = StateGraph(SQLAgentState)
    builder.add_node("understand", understand)
    builder.add_node("retrieve_schema", retrieve_schema)
    builder.add_node("generate_sql", generate_sql)
    builder.add_node("validate", validate)
    builder.add_node("execute_sql", execute_sql)
    builder.add_node("verify_result", make_verify_result(max_repairs))
    builder.add_node("diagnose_error", diagnose_error)
    builder.add_node("repair_sql", repair_sql)
    builder.add_node("respond", respond)

    builder.add_edge(START, "understand")
    builder.add_edge("understand", "retrieve_schema")
    builder.add_edge("retrieve_schema", "generate_sql")
    builder.add_edge("generate_sql", "validate")
    builder.add_conditional_edges(
        "validate", route_after_check, {"ok": "execute_sql", "repair": "diagnose_error", "give_up": "respond"}
    )
    builder.add_conditional_edges(
        "execute_sql", route_after_check, {"ok": "verify_result", "repair": "diagnose_error", "give_up": "respond"}
    )
    builder.add_conditional_edges(
        "verify_result", route_after_verify, {"ok": "respond", "repair": "diagnose_error"}
    )
    builder.add_edge("diagnose_error", "repair_sql")
    builder.add_edge("repair_sql", "validate")
    builder.add_edge("respond", END)
    return builder.compile()
