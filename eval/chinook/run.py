"""Chinook eval: 20 hand-checked questions, three setups, one report.

    uv run python -m eval.chinook.run --oracle            # free: gold SQL as answers, checks the pipeline
    uv run python -m eval.chinook.run --limit 3 --yes     # paid: 3 questions x 3 setups
    uv run python -m eval.chinook.run --yes               # paid: all 20 questions x 3 setups
    uv run python -m eval.chinook.run --setup repair --yes

Setups:
  plain      one prompt (CREATE TABLE statements + question), the SQL taken from the
             reply. No sample values, join list, structured output or repair. The SQL
             still passes the guard's safety checks before it runs (CLAUDE.md safety rules).
  no_repair  the real graph with max_repairs=0
  repair     the real graph with max_repairs=3

Results go to data/eval/chinook_<model>/: one <setup>.jsonl per setup (a line per
question, appended as it finishes) and report.md. Re-running the same command
resumes: questions already in a .jsonl are skipped, so nothing is paid for twice.
"""

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

import openai
from dotenv import load_dotenv
from langchain_core.callbacks import UsageMetadataCallbackHandler
from sqlalchemy import MetaData
from sqlalchemy.schema import CreateTable

from backend.database.connection import readonly_engine, run_query
from backend.graph.build import initial_state
from backend.graph.nodes import MAX_REPAIR_ATTEMPTS
from backend.llm.client import get_llm
from backend.security.sql_guard import validate_sql
from eval.chinook.graph import build_graph
from eval.chinook.scorer import compare_rows

load_dotenv()

MODEL = os.getenv("MODEL_NAME", "unknown")  # --oracle runs without an LLM configured
QUESTIONS = Path(__file__).resolve().parent / "questions.json"
OUT_ROOT = Path("data/eval")
SETUPS = ("plain", "no_repair", "repair")
DIFFICULTIES = ("easy", "medium", "hard")

# CLAUDE.md: say the expected cost before any run of more than 20 LLM calls.
CONFIRM_ABOVE_CALLS = 20

# Price per token (input, output) for the cost line. Add your model; the provider's
# dashboard is the real bill.
PRICES: dict[str, tuple[float, float]] = {}

PLAIN_PROMPT = (
    "You are a text-to-SQL system for a PostgreSQL database.\n\n"
    "Database schema:\n{schema}\n\n"
    "Question: {question}\n\n"
    "Write one PostgreSQL query that answers the question. "
    "Reply with only the SQL inside a ```sql code block."
)


def load_questions(limit: int | None) -> list[dict]:
    questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    return questions[:limit] if limit else questions


def create_table_schema() -> str:
    """The plain setup's schema: CREATE TABLE statements, nothing added."""
    metadata = MetaData()
    metadata.reflect(bind=readonly_engine)
    return "\n\n".join(
        str(CreateTable(table).compile(readonly_engine)).strip() for table in metadata.sorted_tables
    )


def extract_sql(text: str) -> str:
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.S | re.I)
    sql = m.group(1) if m else text
    return " ".join(sql.split()).rstrip(";").strip()


def tokens_of(usage: UsageMetadataCallbackHandler) -> tuple[int, int]:
    totals = next(iter(usage.usage_metadata.values()), {})
    return totals.get("input_tokens", 0), totals.get("output_tokens", 0)


async def run_plain(q: dict, schema: str, usage) -> dict:
    prompt = PLAIN_PROMPT.format(schema=schema, question=q["question"])
    reply = await get_llm().ainvoke(prompt, config={"callbacks": [usage]})
    content = reply.content if isinstance(reply.content, str) else str(reply.content)
    sql = extract_sql(content)
    result = {"pred": sql, "rows": [], "repairs": 0, "llm_calls": 1, "error": None}
    if not sql:
        return {**result, "status": "failed", "error": "no SQL in the reply"}
    # safety checks only (no known tables/columns): this setup gets no hints from the guard
    errors = validate_sql(sql)
    if errors:
        return {**result, "status": "failed", "error": errors[0]}
    try:
        rows = await asyncio.to_thread(run_query, sql)
    except Exception as e:
        return {**result, "status": "failed", "error": f"database error: {e}"}
    return {**result, "status": "ok", "rows": rows}


async def run_agent(q: dict, graph, usage) -> dict:
    state = dict(initial_state(q["question"]))
    attempts = 0
    async for update in graph.astream(state, config={"callbacks": [usage]}, stream_mode="updates"):
        for node, out in update.items():
            state.update(out or {})
            if node in ("generate_sql", "repair_sql"):
                attempts += 1
    return {
        "pred": state["sql"],
        "rows": state["result"],
        "status": state["status"],
        "repairs": state["attempts"],
        "llm_calls": attempts,
        "error": state["errors"][-1] if state["errors"] else None,
        "error_category": state.get("error_category") or None,
    }


async def run_oracle(q: dict) -> dict:
    rows = await asyncio.to_thread(run_query, q["gold_sql"])
    return {"pred": q["gold_sql"], "rows": rows, "status": "ok", "repairs": 0, "llm_calls": 0, "error": None}


async def run_question(setup: str, q: dict, gold_rows: list[dict], ctx: dict, sem) -> dict:
    usage = UsageMetadataCallbackHandler()
    async with sem:
        started = time.monotonic()
        try:
            if setup == "oracle":
                r = await run_oracle(q)
            elif setup == "plain":
                r = await run_plain(q, ctx["schema"], usage)
            else:
                r = await run_agent(q, ctx["graphs"][setup], usage)
        except openai.APIError:
            raise  # the provider (429, 5xx, timeout): not saved, so the next run retries it
        except Exception as e:
            # the model's fault (no tool call, output that doesn't fit SQLResponse):
            # the app would fail this question too, so it's recorded as a wrong answer
            r = {"pred": "", "rows": [], "status": "failed", "repairs": 0, "llm_calls": 1,
                 "error": f"model output error: {type(e).__name__}: {e}"}
        seconds = time.monotonic() - started
    tokens_in, tokens_out = tokens_of(usage)
    correct = r["status"] == "ok" and compare_rows(gold_rows, r["rows"], q["ordered"])
    return {
        "id": q["id"],
        "setup": setup,
        "model": MODEL,
        "difficulty": q["difficulty"],
        "question": q["question"],
        "gold": q["gold_sql"],
        "pred": r["pred"],
        "correct": correct,
        "status": r["status"],
        "repairs": r["repairs"],
        "llm_calls": r["llm_calls"],
        "error": r["error"],
        "error_category": r.get("error_category"),
        "rows_returned": len(r["rows"]),
        "rows_preview": r["rows"][:5],
        "seconds": round(seconds, 2),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
    }


def load_done(path: Path) -> dict[int, dict]:
    if not path.exists():
        return {}
    done = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            done[r["id"]] = r
    return done


async def run_setup(setup, pending, gold, ctx, path: Path, concurrency: int) -> int:
    """Run the pending questions for one setup, appending each result. Returns failures."""
    sem = asyncio.Semaphore(concurrency)

    async def guarded(q):
        try:
            return await run_question(setup, q, gold[q["id"]], ctx, sem)
        except Exception as e:
            return {"id": q["id"], "exception": f"{type(e).__name__}: {e}"}

    failures = 0
    with path.open("a", encoding="utf-8") as f:
        for coro in asyncio.as_completed([guarded(q) for q in pending]):
            r = await coro
            if "exception" in r:
                failures += 1
                print(f"  [{setup}] question {r['id']} failed, will retry on the next run: {r['exception'][:160]}")
                continue
            f.write(json.dumps(r, default=str) + "\n")
            f.flush()  # a crash keeps everything finished so far
            mark = "ok " if r["correct"] else "BAD"
            print(f"  [{setup}] {mark} q{r['id']:>2} ({r['difficulty']}, {r['repairs']} repairs, {r['seconds']}s)")
    return failures


def summary_row(setup: str, results: list[dict]) -> str:
    n = len(results)
    correct = sum(r["correct"] for r in results)
    by_diff = []
    for d in DIFFICULTIES:
        rs = [r for r in results if r["difficulty"] == d]
        by_diff.append(f"{sum(r['correct'] for r in rs)}/{len(rs)}" if rs else "-")
    repaired = [r for r in results if r["repairs"] > 0]
    recovered = sum(r["correct"] for r in repaired)
    calls = sum(r["llm_calls"] for r in results)
    tin = sum(r["input_tokens"] for r in results)
    tout = sum(r["output_tokens"] for r in results)
    price_in, price_out = PRICES.get(MODEL, (None, None))
    cost = f"${tin * price_in + tout * price_out:.4f}" if price_in is not None else "unknown"
    median = statistics.median(r["seconds"] for r in results) if results else 0
    return (
        f"| {setup} | {correct}/{n} ({100 * correct / n:.0f}%) | {' | '.join(by_diff)} "
        f"| {len(repaired)} / {recovered} | {calls} | {tin:,} / {tout:,} | {cost} | {median:.1f}s |"
    )


def report(setups, out_dir: Path) -> str:
    lines = [
        f"Model: {MODEL}",
        "",
        "| Setup | Correct | Easy | Medium | Hard | Repaired / then correct | LLM calls | Tokens in / out | Cost | Median time |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for setup in setups:
        results = list(load_done(out_dir / f"{setup}.jsonl").values())
        if results:
            lines.append(summary_row(setup, results))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--setup", choices=(*SETUPS, "all"), default="all")
    parser.add_argument("--limit", type=int, help="only the first N questions")
    parser.add_argument("--concurrency", type=int, default=3, help="questions in flight at once")
    parser.add_argument("--oracle", action="store_true", help="gold SQL as answers; no LLM calls")
    parser.add_argument("--yes", action="store_true", help=f"confirm a run of more than {CONFIRM_ABOVE_CALLS} LLM calls")
    args = parser.parse_args()

    questions = load_questions(args.limit)
    setups = ["oracle"] if args.oracle else (list(SETUPS) if args.setup == "all" else [args.setup])

    # folder-safe on every OS: "qwen/qwen3:8b" -> "qwen3-8b"
    model_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", MODEL.split("/")[-1]).strip("-") or "unknown"
    out_dir = OUT_ROOT / ("chinook_oracle" if args.oracle else f"chinook_{model_slug}")
    out_dir.mkdir(parents=True, exist_ok=True)

    pending = {}
    for setup in setups:
        done = load_done(out_dir / f"{setup}.jsonl")
        pending[setup] = [q for q in questions if q["id"] not in done]
        print(f"{setup}: {len(questions)} questions, {len(done)} done, {len(pending[setup])} to run")

    if not args.oracle:
        low = sum(len(p) for p in pending.values())
        high = sum(len(p) * (1 + (MAX_REPAIR_ATTEMPTS if s == "repair" else 0)) for s, p in pending.items())
        if high > CONFIRM_ABOVE_CALLS and not args.yes:
            print(f"\nThis run makes about {low} to {high} LLM calls with {MODEL}.")
            print("Check the price per token for this model, then run again with --yes.")
            return

    # the gold rows are the answer key: computed once, never shown to the model
    gold = {}
    for q in questions:
        gold[q["id"]] = run_query(q["gold_sql"])
        if not gold[q["id"]]:
            print(f"  warning: gold SQL for question {q['id']} returns no rows; check it")

    ctx = {}
    if "plain" in setups:
        ctx["schema"] = create_table_schema()
    ctx["graphs"] = {"no_repair": build_graph(0), "repair": build_graph(MAX_REPAIR_ATTEMPTS)}

    async def run_all() -> int:
        # one event loop for every setup: the LLM client's connections belong to it
        failures = 0
        for setup in setups:
            if pending[setup]:
                failures += await run_setup(
                    setup, pending[setup], gold, ctx, out_dir / f"{setup}.jsonl", args.concurrency
                )
        return failures

    failures = asyncio.run(run_all())

    text = report(setups, out_dir)
    (out_dir / "report.md").write_text(text + "\n", encoding="utf-8")
    print("\n" + text)
    if failures:
        print(f"\n{failures} question(s) failed on the provider side; run the same command again to retry them.")
        sys.exit(1)


if __name__ == "__main__":
    main()
