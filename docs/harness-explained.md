# How the harness works

A guide to every file the agent and the Chinook eval use, in the order a question flows through
them. Line numbers match the files as they are today; if you edit a file, they will shift.

Contents

1. The big picture
2. The journey of one question
3. `backend/database/connection.py`: running SQL safely
4. `backend/database/schema.py`: describing the database to the LLM
5. `backend/llm/client.py`: talking to the LLM
6. `backend/security/sql_guard.py`: checking SQL before it runs
7. `backend/graph/state.py`: the agent's memory for one question
8. `backend/graph/nodes.py`: the steps
9. `backend/graph/build.py`: wiring the steps into a graph
10. The eval: `eval/chinook/`
11. The safety layers, all in one place
12. What the harness cannot do
13. Try it and break it
14. Glossary

---

## 1. The big picture

"Harness" means everything around the LLM. The LLM itself only does one thing: it reads a
prompt and writes SQL. The harness does the rest:

| Job | Who does it | File |
|---|---|---|
| Describe the database to the LLM | harness | `schema.py` |
| Write SQL | **LLM** | called from `nodes.py` through `client.py` |
| Force the reply into a fixed shape | harness | `client.py` |
| Check the SQL is safe and uses real names | harness | `sql_guard.py` |
| Run it safely | harness + Postgres | `connection.py` |
| Notice a suspicious result | harness | `nodes.py` (`check_result`) |
| Explain the error and ask for a fix | harness, then **LLM** | `nodes.py` (`diagnose_error`, `repair_sql`) |
| Decide what happens next | harness | `build.py` (the routing functions) |

So the "self-healing" is not magic inside the model. It is plain Python that catches an error,
turns it into a clear instruction, and calls the model again.

The files depend on each other like this (an arrow means "imports"):

```
connection.py   schema.py   client.py   sql_guard.py   state.py
      \             |           |            |            /
       \            |           |            |           /
        +-----------+-----------+------------+----------+
                                |
                            nodes.py
                                |
                            build.py   <- the app's graph (used by the API)
                                |
                  eval/chinook/graph.py  <- the same graph with the repair limit as a parameter
                                |
                  eval/chinook/run.py    <- runs the questions, scores them, writes the report
```

**What is `__init__.py`?** Every folder (`backend/`, `backend/graph/`, ...) has an empty
`__init__.py`. It tells Python "this folder is a package", so `from backend.graph.nodes import
validate` works. It is empty because there is nothing to set up; its existence is the point.

---

## 2. The journey of one question

The graph in `build.py`:

```
START
  |
understand          reset errors and the repair counter
  |
retrieve_schema     read tables, columns, keys, sample values
  |
generate_sql        LLM call #1 -> SQLResponse(sql, tables_used, reasoning)
  |
validate  ------------------------------+  errors?  -> diagnose_error
  | no errors                           |
execute_sql  ---------------------------+  errors?  -> diagnose_error
  | rows came back                      |
verify_result  -------------------------+  looks wrong (once)? -> diagnose_error
  | looks fine                          |
respond  <------------------------------+  repair budget used up? -> respond (failed)
  |                                     |
 END                              diagnose_error   put a category on the error
                                        |
                                   repair_sql      LLM call #2, #3, #4 (one per repair)
                                        |
                                   back to validate
```

### Example A: a question that works first time

"How many tracks are in the database?"

| Step | What happens | State after it |
|---|---|---|
| understand | resets counters | `errors=[]`, `attempts=0` |
| retrieve_schema | reads Chinook's 11 tables | `schema="album(...)\n..."` |
| generate_sql | LLM writes `SELECT COUNT(*) FROM track` | `sql=...` |
| validate | guard finds no problems | `errors=[]` |
| execute_sql | Postgres returns `[{"count": 3503}]` | `result=[...]` |
| verify_result | not empty, not all NULL | nothing changes |
| respond | | `status="ok"`, `answer="Query returned 1 row(s)."` |

One LLM call in total.

### Example B: a question that needs one repair

Suppose the model writes `SELECT COUNT(*) FROM tracks` (plural, wrong).

| Step | What happens | State after it |
|---|---|---|
| validate | guard: `unknown table: tracks` | `errors=["unknown table: tracks"]` |
| router | errors, and `attempts (0) < 3` | goes to diagnose_error |
| diagnose_error | the text contains "unknown table" | `error_category="unknown_table"` |
| repair_sql | LLM gets the question, schema, bad SQL, the error, and the hint "use the exact table name from the schema" | `sql="SELECT COUNT(*) FROM track"`, `attempts=1` |
| validate | no problems now | `errors=[]` |
| execute_sql, verify_result, respond | as in Example A | `status="ok"`, `attempts=1` |

Two LLM calls. In the eval this shows as "1 repairs".

### Example C: a hopeless question

If every attempt fails: generate (attempts 0) fails, repair (1) fails, repair (2) fails,
repair (3) fails. Now `attempts (3) >= MAX_REPAIR_ATTEMPTS (3)`, so the router sends it to
`respond`, which sets `status="failed"`. Maximum LLM calls per question: 1 + 3 = **4**.

---

## 3. `backend/database/connection.py`: running SQL safely

This file answers: "how do we run a query so it can't harm the database or hang forever?"

```python
1   import os
3   from dotenv import load_dotenv
4   from sqlalchemy import create_engine, text
5   from sqlalchemy.engine import make_url
6   from sqlalchemy.orm import Session
8   load_dotenv()
```
- `load_dotenv()` reads `.env` and puts each line into `os.environ`, so the code can read
  `TARGET_DB_URL` without the password ever being written in the code.

```python
12  readonly_url = make_url(os.environ["TARGET_DB_URL"]).set(drivername="postgresql+psycopg2")
```
- `os.environ["TARGET_DB_URL"]` uses square brackets, so the program crashes at once if the
  value is missing. That is on purpose: better to fail loudly than connect to the wrong place.
- `make_url` parses the URL into parts (user, password, host, port, database).
- `.set(drivername=...)` forces the `psycopg2` driver. Cloud providers give `postgres://...`,
  which SQLAlchemy doesn't accept; this fixes it without string surgery that could break a
  password containing `@` or `/`.

```python
17  readonly_engine = create_engine(
18      readonly_url, pool_size=5, execution_options={"postgresql_readonly": True}
19  )
```
- An **engine** is SQLAlchemy's "factory" for database connections. Creating it does not
  connect yet; it connects the first time it is used.
- `pool_size=5`: opening a Postgres connection is slow (tens of milliseconds), so the engine
  keeps up to 5 open connections and reuses them. This is the **connection pool**.
- `postgresql_readonly: True`: every transaction starts as `BEGIN READ ONLY`. Even if the
  guard missed a write and the login had write rights, Postgres would refuse it.

```python
21  STATEMENT_TIMEOUT_MS = 5000
22  MAX_ROWS = 1000
```
- Two limits from the safety rules: 5 seconds per query, 1,000 rows per result.

```python
25  def get_session():
26      with Session(readonly_engine) as session:
27          yield session
```
- Used by the API (FastAPI's `Depends`), not by the agent. `yield` hands out a session and
  closes it automatically when the request ends.

```python
30  def run_query(sql: str) -> list[dict]:
31      with readonly_engine.connect() as conn:
32          conn.execute(text(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}"))
33          result = conn.execute(text(sql))
34          return [dict(row._mapping) for row in result.fetchmany(MAX_ROWS)]
```
- Line 31: borrow a connection from the pool; `with` returns it when done, even on error.
- Line 32: tell Postgres "cancel any statement on this connection that runs over 5 s". The
  database enforces this, not Python.
- Line 33: `text(sql)` marks the string as raw SQL and runs it.
- Line 34: `fetchmany(1000)` reads at most 1,000 rows, then stops. `row._mapping` turns a row
  into `{"column_name": value}`, so the result is a list of dicts that is easy to compare and
  turn into JSON.

```python
37  if __name__ == "__main__":
38      with readonly_engine.connect() as conn:
39          assert conn.execute(text("SELECT 1")).scalar() == 1
40          assert conn.execute(text("SHOW transaction_read_only")).scalar() == "on"
```
- A self-check that runs only with `uv run python -m backend.database.connection`. It proves
  the connection works and that the transaction really is read-only.

---

## 4. `backend/database/schema.py`: describing the database to the LLM

The LLM has never seen your database. This file builds the text that tells it what exists.

```python
6   SAMPLE_COUNT = 3
7   SAMPLE_MAX_CHARS = 30  # long text would bloat the prompt
```

```python
10  def _sample_values(engine: Engine, col) -> list[str]:
11      stmt = select(col).where(col.isnot(None)).distinct().limit(SAMPLE_COUNT)
12      try:
13          with engine.connect() as conn:
14              return [str(v)[:SAMPLE_MAX_CHARS] for v in conn.execute(stmt).scalars()]
15      except SQLAlchemyError:
16          return []  # one unreadable column shouldn't lose the whole schema
```
- Builds `SELECT DISTINCT col FROM table WHERE col IS NOT NULL LIMIT 3` with SQLAlchemy
  instead of writing the string by hand.
- Each value is cut to 30 characters.
- **Why samples matter:** without them the model guesses `WHERE name = 'rock'`; with them it
  sees the real value `'Rock'`. This is one of the harness's biggest wins.
- The leading `_` means "private helper, only used inside this file".

```python
30  metadata = MetaData()
31  metadata.reflect(bind=engine, resolve_fks=False)
```
- **Reflection** = asking the database "what tables and columns do you have?" and building
  Python objects from the answer.
- `resolve_fks=False`: some Spider databases declare foreign keys to tables that don't exist.
  Not resolving them avoids a crash; the target name is still kept.

```python
34  for table_name, table in metadata.tables.items():
35      pk_names = {c.name for c in table.primary_key.columns}
37      for col in table.columns:
38          fk = list(col.foreign_keys)
39          is_key = col.name in pk_names or bool(fk)
40          columns.append({
41              "name": col.name,
42              "type": str(col.type),
43              "pk": col.name in pk_names,
44              "foreign_key": fk[0].target_fullname if fk else None,
46              "samples": _sample_values(engine, col)
47              if isinstance(col.type, String) and not is_key
48              else [],
49          })
```
- For every column it records the name, the type (`INTEGER`, `VARCHAR(160)`), whether it is
  a primary key, and where its foreign key points (for example `artist.artist_id`).
- Samples are read **only for text columns that are not keys**: id numbers tell the model
  nothing useful.
- The result is a dict: `{"album": [ {...column...}, ... ], "artist": [...], ...}`.

```python
54  def format_schema(tables: dict) -> str:
...
59              text = f"{c['name']} {c['type']}"
60              if c["pk"]:
61                  text += " PK"
62              if c["foreign_key"]:
63                  text += f" -> {c['foreign_key']}"
64                  joins.append(f"{table_name}.{c['name']} = {c['foreign_key']}")
65              if c["samples"]:
66                  text += " [e.g. " + ", ".join(repr(v) for v in c["samples"]) + "]"
...
68          lines.append(f"{table_name}({', '.join(parts)})")
69      if joins:
70          lines += ["", "Joins:", *joins]
```
- Turns the dict into compact text, one line per table, then a list of join paths. The shape
  (the sample values here are made up for illustration):

```
album(album_id INTEGER PK, title VARCHAR(160) [e.g. 'Some Title', ...], artist_id INTEGER -> artist.artist_id)
...
Joins:
album.artist_id = artist.artist_id
track.album_id = album.album_id
...
```
- The **join list** spells out how tables connect, so the model doesn't have to guess
  `ON track.album_id = album.album_id`.
- `repr(v)` prints a string with quotes (`'Rock'`), which reminds the model it is a string.

Lines 74 to 87 are a self-check on a tiny in-memory SQLite database (`sqlite://`): two tables
and one foreign key, so the reflection logic is tested without Postgres.

---

## 5. `backend/llm/client.py`: talking to the LLM

```python
10  class SQLResponse(BaseModel):
11      """The final SQL answer for the user's question."""
14      sql: str = Field(description="Exactly one SQL statement and nothing else: ...")
18      tables_used: list[str] = Field(description="Names of the tables the SQL reads from.")
19      reasoning: str = Field(description="One or two sentences on why this query answers the question.")
```
- A **Pydantic model**: a class that describes the exact shape of the answer we want.
- The `description` texts are not just comments. LangChain sends them to the LLM as part of
  the tool definition, so they act as instructions ("no markdown, no explanation in `sql`").
- `reasoning` gives the model a place to explain itself, which keeps explanations out of `sql`.

```python
22  def get_llm():
24      session_id = os.getenv("LLM_SESSION_ID")
26      return ChatOpenAI(
27          base_url=os.environ["BASE_URL"],
28          api_key=os.environ["LLM_API_KEY"],
29          model=os.environ["MODEL_NAME"],
30          temperature=float(os.getenv("TEMPERATURE", 0)),
31          default_headers={"x-opencode-session": session_id} if session_id else None,
32      )
```
- `ChatOpenAI` speaks the OpenAI API format. Groq, Gemini, OpenRouter, Ollama and vLLM all
  offer the same format, so changing provider is only a `.env` change.
- `temperature=0`: always pick the most likely next token, so runs are (nearly) repeatable.
- The `x-opencode-session` header was for the original author's provider. If you don't set
  `LLM_SESSION_ID`, it is not sent.

```python
35  def get_structured_llm():
39      return get_llm().with_structured_output(SQLResponse, method="function_calling")
```
This one line does a lot. `with_structured_output` with `method="function_calling"`:

1. Turns `SQLResponse` into a **tool definition** (a JSON schema named `SQLResponse` with fields
   `sql`, `tables_used`, `reasoning` and their descriptions).
2. Sends it with `tool_choice` forcing the model to call that tool, so it can't answer in prose.
3. Reads the tool call's arguments from the reply and builds a real `SQLResponse` object.
4. If the model doesn't call the tool, or the arguments don't fit, it raises an exception.

Step 4 is why very small models sometimes "fail before SQL": they can't produce a valid tool
call. The eval records that as `model output error`.

---

## 6. `backend/security/sql_guard.py`: checking SQL before it runs

The guard reads the SQL as a **syntax tree** (AST), not as text. A text check for the word
`DROP` blocks the safe query `SELECT 'drop' AS word` and can be fooled by tricks. A tree can't
be fooled that way: a `DROP` statement is a `Drop` node, whatever the spelling.

```python
8   FORBIDDEN_EXPR = (
9       exp.Insert, exp.Update, exp.Delete, exp.Drop,
13      exp.Alter, exp.Create, exp.Grant, exp.TruncateTable,
17  )
```
- The node types that mean "write or change something".

```python
20  def _did_you_mean(name: str, candidates: set[str]) -> str:
21      close = difflib.get_close_matches(name, sorted(candidates), n=3, cutoff=0.6)
22      return f". Did you mean: {', '.join(close)}?" if close else ""
```
- `difflib` finds similar strings: `first_nam` gives "Did you mean: first_name?". This hint
  goes into the repair prompt, so the model knows exactly what to fix.

```python
34      try:
35          statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
36      except Exception as e:
37          return [f"syntax error: {e}"]
39      if len(statements) != 1:
40          return ["only a single SQL statement is allowed"]
```
- `sqlglot.parse` builds the tree using PostgreSQL grammar. If it can't, that's a syntax error.
- Exactly one statement: blocks `SELECT 1; DROP TABLE customer`.

```python
48      if not isinstance(stmt, (exp.Select, exp.With, exp.SetOperation)):
49          errors.append(f"only SELECT / WITH...SELECT statements are allowed, ...")
```
- **Allowlist** of the top-level statement: `SELECT`, `WITH ... SELECT`, or a set operation
  (`UNION`, `INTERSECT`, `EXCEPT`).

```python
51      for forbidden in FORBIDDEN_EXPR:
52          if stmt.find(forbidden):
53              errors.append(f"disallowed operation: {forbidden.__name__}")
```
- `stmt.find(...)` searches the **whole tree**, so a `DELETE` hidden inside a CTE is still found.

```python
57      cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE)}
```
- In `WITH x AS (...) SELECT * FROM x`, `x` looks like a table but isn't a real one. Collect
  these names so they aren't flagged as unknown.

```python
59      if known_tables is not None:
60          for table in stmt.find_all(exp.Table):
61              name = table.name.lower()
62              if name not in cte_names and name not in known_tables:
63                  errors.append(f"unknown table: {table.name}")
```
- Every table in the query must exist in the schema (or be a CTE).
- `known_tables is None` means "skip this check". The eval's `plain` setup calls
  `validate_sql(sql)` with no names, so it gets only the safety checks, no hints.

Lines 65 to 98 check columns:
- `alias_to_table` maps aliases to real tables: in `FROM customer c`, `c` maps to `customer`.
- `select_aliases` collects names from `AS n`, so `ORDER BY n` isn't flagged.
- A **qualified** column (`c.first_name`): look up the table and check the column is on it.
- An **unqualified** column (`first_name`): accept it if it exists on *any* table in the query.
  This is looser than it could be (see section 12).

Lines 103 to 130 are self-checks: safe queries that must pass, and bad ones that must fail.

---

## 7. `backend/graph/state.py`: the agent's memory for one question

```python
10  class SQLAgentState(TypedDict):
11      question: str
13      history: list[Turn]          # earlier chat turns (question, SQL, status), no rows
14      schema: str                  # the text from format_schema
15      schema_tables: list[str]     # table names, for the guard
16      schema_columns: dict[str, list[str]]   # table -> column names, for the guard
17      sql: str                     # the latest SQL attempt
18      tables_used: list[str]
19      reasoning: str
20      errors: list[str]            # problems with the latest attempt; empty means fine
21      error_category: str          # set by diagnose_error
22      attempts: int                # number of repairs so far
23      result: list[dict]           # rows from execute_sql
25      result_flagged: bool         # verify_result has already complained once
26      answer: str
27      status: str                  # "ok" or "failed"
```
- A `TypedDict` is a normal dict with declared keys and types. It is the **one shared
  notebook** that every node reads and writes.
- Each node returns **only the keys it changes**. LangGraph merges that into the state by
  replacing those keys. Example: `validate` returns `{"errors": [...]}` and nothing else.
- `errors` is replaced on every check, not appended to. That is why routing can simply ask
  "is `errors` empty right now?".

---

## 8. `backend/graph/nodes.py`: the steps

### Constants (lines 9 to 18)
- `MAX_REPAIR_ATTEMPTS = 3`: at most 3 repairs per question.
- `MAX_HISTORY_TURNS = 5`: only the last 5 chat turns go into the prompt.
- `QUERY_WALL_CLOCK_SECONDS = 10`: a Python-side backstop above Postgres's 5 s timeout, in
  case the database timeout fails to fire (network stall, driver hang).

### Error categories (lines 22 to 59)

```python
22  _CATEGORY_MATCHERS = [
23      ("suspicious_result", lambda e: e.startswith("result check")),
24      ("unknown_table", lambda e: "unknown table" in e or ("relation" in e and "does not exist" in e)),
25      ("unknown_column", lambda e: "column" in e),
...
```
- A list of (category, test) pairs. Each `lambda` is a tiny function that checks the
  lowercased error text.
- **Order matters.** `classify_error` returns the first match. `suspicious_result` comes first,
  because its message ("the output column 'x' is NULL...") contains the word "column" and would
  otherwise be classed as `unknown_column`.
- It recognises messages from both the guard (`unknown table: x`) and Postgres
  (`relation "x" does not exist`).

`_CATEGORY_HINTS` maps each category to one instruction for the repair prompt. For example
`unknown_table` says "use the exact table name from the schema (check singular vs plural)".
A specific hint gives the model a much better chance than "it failed, try again".

### `format_history` (lines 62 to 81)
- Builds the "earlier in this conversation" block for follow-ups like "only rock".
- Only questions and SQL, never rows: rows cost tokens and would send data to the LLM.
- A failed turn shows `SQL: none, this turn failed`, so the model doesn't copy wrong SQL.
- The eval always passes an empty history, so this returns `""` there.

### The nodes

**`understand` (line 84)**: returns `{"errors": [], "attempts": 0}`. A clean start.

**`retrieve_schema` (lines 88 to 94)**
```python
89      tables = await asyncio.to_thread(reflect_schema, readonly_engine)
```
- `reflect_schema` is normal blocking code (it waits for the database). `asyncio.to_thread`
  runs it in a worker thread so other questions can keep going meanwhile.
- It saves three things: the text for the prompt, and the table and column lists for the guard.

**`generate_sql` (lines 97 to 106)**
```python
98      prompt = (
99          f"Database schema:\n{state['schema']}\n\n"
100         f"{format_history(state['history'])}"
101         f"Question: {state['question']}\n\n"
102         "Write a single read-only SQL query (SELECT or WITH ... SELECT only) "
103         "that answers the question using only the tables and columns above."
104     )
105     result: SQLResponse = await get_structured_llm().ainvoke(prompt)
```
- The whole prompt is: schema, history, question, instruction. That's all the model sees.
- `ainvoke` is the async version of `invoke`, so waiting for the LLM doesn't block others.

**`validate` (lines 109 to 113)**: lowercases the schema names, calls `validate_sql`, and
returns `{"errors": errors}`. An empty list means "go ahead".

**`execute_sql` (lines 116 to 125)**
```python
118         rows = await asyncio.wait_for(
119             asyncio.to_thread(run_query, state["sql"]), timeout=QUERY_WALL_CLOCK_SECONDS
120         )
121         return {"result": rows, "errors": []}
122     except TimeoutError:
123         return {"errors": [f"query exceeded the {QUERY_WALL_CLOCK_SECONDS}s wall-clock limit"]}
124     except Exception as e:
125         return {"errors": [f"database error: {e}"]}
```
- Runs the query in a thread, with a 10 s limit on top.
- **Any database error becomes data, not a crash.** The error text goes into `errors`, which
  starts the repair path. This is the core of self-healing.

**`check_result` (lines 128 to 143)**: returns a reason if the rows look wrong:
- no rows at all, or
- one output column is NULL in every row.

The docstring explains why it is careful: in Spider's correct answers, 14.8% return no rows.
An empty result is often right, so it is only a "please double-check", not an error.

**`make_verify_result` (lines 146 to 156)**
```python
150     def verify_result(state: SQLAgentState) -> dict:
151         if state["result_flagged"] or state["attempts"] >= max_repairs:
152             return {}
153         reason = check_result(state["result"])
154         return {"errors": [reason], "result_flagged": True} if reason else {}
```
- A **function that builds a function**. The outer one takes `max_repairs` and returns the node.
  That way the eval can build it with 0 (no repair) or 3.
- It complains **at most once** per question (`result_flagged`), and only if repairs are left.
- The repair hint for this case says "if this result really is right, return the same SQL",
  so a correct empty answer can survive.

**`diagnose_error` (line 159)**: `{"error_category": classify_error(state["errors"][-1])}`.
`[-1]` is the last error in the list.

**`repair_sql` (lines 163 to 181)**: like `generate_sql`, but the prompt adds three things:
the previous SQL, the error message, and the hint for its category. It returns the new SQL and
`attempts + 1`.

**`respond` (lines 184 to 193)**: if errors remain, `status="failed"` with the last error;
otherwise `status="ok"` and a row count.

Lines 196 to 227 are self-checks for `classify_error`, `format_history`, `check_result` and
`verify_result`. They need no LLM and no database.

---

## 9. `backend/graph/build.py`: wiring the steps into a graph

### The routers (lines 18 to 28)

```python
18  def _route_after_check(state: SQLAgentState) -> str:
19      if not state["errors"]:
20          return "ok"
21      if state["attempts"] >= MAX_REPAIR_ATTEMPTS:
22          return "give_up"
23      return "repair"
```
- A **router** is a function that looks at the state and returns a label. It doesn't change
  anything. It is used after both `validate` and `execute_sql`.

```python
26  def _route_after_verify(state: SQLAgentState) -> str:
28      return "repair" if state["errors"] else "ok"
```
- No "give up" branch needed: `verify_result` only raises an error while repairs are left.

### Building the graph (lines 31 to 61)

```python
31  builder = StateGraph(SQLAgentState)
32  builder.add_node("understand", understand)
...
42  builder.add_edge(START, "understand")
43  builder.add_edge("understand", "retrieve_schema")
...
47  builder.add_conditional_edges(
48      "validate", _route_after_check, {"ok": "execute_sql", "repair": "diagnose_error", "give_up": "respond"}
49  )
...
58  builder.add_edge("repair_sql", "validate")
61  graph = builder.compile()
```
- `StateGraph(SQLAgentState)` creates an empty graph that carries this state type.
- `add_node(name, function)` registers a step.
- `add_edge(a, b)` means "after a, always go to b".
- `add_conditional_edges(a, router, {label: next})` means "after a, call the router, and go
  wherever its label points".
- **`repair_sql -> validate` (line 58) is the loop.** Repaired SQL goes through the guard
  again; nothing skips the safety check.
- `compile()` checks the wiring (no missing nodes, no dead ends) and returns a runnable graph.

**What LangGraph adds** over a `while` loop: the flow is declared in one place, every step can
be **streamed** (the API sends one event per node), and later phases get pause/resume
(checkpointer) and human approval (`interrupt`) for free. **What it costs:** another library
to learn, and errors can be harder to trace than in plain Python.

### `initial_state` (lines 64 to 81)
Returns a state with every key set to an empty value. LangGraph needs all keys present, so a
node reading `state["result_flagged"]` never hits a `KeyError`.

### The self-check (lines 84 to 107)
- `draw_ascii()` prints the graph (needs `grandalf`, which is installed).
- Runs one normal question, then a "broken on purpose" question that tells the model to use a
  table that doesn't exist, and checks that a repair happened. **This calls the real LLM.**

---

## 10. The eval: `eval/chinook/`

### `questions.json`
20 questions (6 easy, 8 medium, 6 hard), each with `gold_sql` (the correct answer) and
`ordered` (whether row order counts; only question 20 asks for a sort).

### `scorer.py`: is the answer right?

**Execution accuracy**: run both queries and compare the rows, not the SQL text. Two very
different queries can be equally correct.

```python
17  def _normalize(value):
18      if isinstance(value, bool):
19          return value
20      if isinstance(value, (int, float, Decimal)):
21          return round(float(value), 2)
22      if isinstance(value, (datetime, date)):
23          return value.isoformat()
24      return value
```
- Postgres returns `Decimal('3.98')`, the model's query might give `3.98`. Rounding both to
  floats with 2 decimals makes them equal.
- `bool` is checked first because in Python `True` is also an `int`.

```python
27  def _row_key(row: dict) -> tuple:
29      values = [_normalize(v) for v in row.values()]
31      return tuple(sorted(values, key=lambda v: (type(v).__name__, str(v))))
```
- Takes only the **values** (column names are ignored) and **sorts** them (column order is
  ignored). So `{"name": "Rock", "n": 1297}` and `{"total": 1297, "genre": "Rock"}` match.
- Sorting by type name first avoids comparing a string with a number, which would crash.

```python
34  def compare_rows(gold, pred, ordered) -> bool:
36      if gold and pred and len(gold[0]) != len(pred[0]):
37          return False
...
40      if ordered:
41          return gold_keys == pred_keys
42      return Counter(gold_keys) == Counter(pred_keys)
```
- A different number of columns is wrong: an extra id column means the question wasn't
  answered as asked.
- `Counter` compares rows as a **multiset**: order doesn't matter, but duplicates do.

### `graph.py`: the same graph, with a repair limit you can change
`build.py` hard-codes `MAX_REPAIR_ATTEMPTS = 3`. The eval also needs 0 (the `no_repair` setup),
so `build_graph(max_repairs)` rebuilds the same wiring with the **same, unchanged nodes**. With
`max_repairs=0`, the first error goes straight to `respond`, and `verify_result` never
complains because `attempts (0) >= 0`.

### `run.py`: running everything

**The three setups** (docstring, lines 8 to 13):

| Setup | Schema | Output | Guard | Repair |
|---|---|---|---|---|
| `plain` | bare `CREATE TABLE` statements | free text, SQL cut out of a code block | safety only | no |
| `no_repair` | full (samples + joins) | `SQLResponse` tool call | safety + names | no |
| `repair` | full | `SQLResponse` tool call | safety + names | up to 3 |

`plain` vs `no_repair` measures **better context**; `no_repair` vs `repair` measures
**self-healing**.

**Settings (lines 46 to 65)**
- `MODEL = os.getenv("MODEL_NAME", "unknown")`: `getenv` with a default, so `--oracle` works
  without an LLM configured.
- `CONFIRM_ABOVE_CALLS = 20`: the cost rule from CLAUDE.md.
- `PRICES = {}`: empty, so cost shows "unknown". Add `"model-name": (price_in, price_out)`
  per token to get a cost.
- `PLAIN_PROMPT`: the one prompt the `plain` setup uses.

**Helpers (lines 68 to 90)**
- `create_table_schema()`: reflects the database and prints each table as `CREATE TABLE ...`.
  This is what you'd paste into a chatbot.
- `extract_sql(text)`: a regex grabs what's inside ` ```sql ... ``` `. Then it squeezes
  whitespace and removes a trailing `;`.
- `tokens_of(usage)`: reads input and output token counts from LangChain's usage callback.

**`run_plain` (lines 93 to 109)**: one LLM call, cut out the SQL, run the guard with no
names (safety only), run the query. Every failure returns `status="failed"` with a reason.

**`run_agent` (lines 112 to 128)**
```python
115     async for update in graph.astream(state, config={"callbacks": [usage]}, stream_mode="updates"):
116         for node, out in update.items():
117             state.update(out or {})
118             if node in ("generate_sql", "repair_sql"):
119                 attempts += 1
```
- `astream(..., stream_mode="updates")` yields `{node_name: what_it_returned}` after each step.
  That is the same mechanism the API uses to stream steps to the browser.
- The loop rebuilds the final state and counts LLM calls (one per generate or repair).
- `config={"callbacks": [usage]}` passes the token counter down to every LLM call inside.

**`run_oracle` (lines 131 to 133)**: uses the gold SQL as the "prediction". No LLM. It must
score 20/20; if not, the data, the scorer or the database is broken.

**`run_question` (lines 136 to 176)**: runs one question for one setup and builds the result
record.
```python
138     async with sem:
...
147         except openai.APIError:
148             raise
149         except Exception as e:
152             r = {"pred": "", ..., "error": f"model output error: ..."}
```
- `sem` (a **semaphore**) lets only `--concurrency` questions run at the same time.
- Two kinds of failure are treated differently, and this matters for honest results:
  - **Provider errors** (`openai.APIError`: 404, 429 rate limit, connection error) are raised
    and **not saved**, so the question runs again next time. It wasn't the model's fault.
  - **Model errors** (no tool call, output that doesn't fit `SQLResponse`) are **saved as
    wrong**, because the app would fail that question too.
- Line 156: correct means "status ok **and** rows match gold".

**`load_done` (lines 179 to 187)**: reads a `.jsonl` file (one JSON object per line) and
returns `{question_id: result}`. That is how **resume** works: done ids are skipped.

**`run_setup` (lines 190 to 212)**
```python
201     with path.open("a", encoding="utf-8") as f:
202         for coro in asyncio.as_completed([guarded(q) for q in pending]):
203             r = await coro
...
208             f.write(json.dumps(r, default=str) + "\n")
209             f.flush()  # a crash keeps everything finished so far
```
- Starts all pending questions; the semaphore limits how many run at once.
- `as_completed` hands back results **in the order they finish**, not the order they started.
  That's why your log showed `q 2, q 3, q 1`.
- Each result is appended and flushed to disk at once, so a crash loses nothing finished.
- `default=str` turns values JSON can't handle (`Decimal`, dates) into strings.

**`summary_row` and `report` (lines 215 to 247)**: build one table row per setup.
"Repaired / then correct" counts questions with `repairs > 0`, and how many of those ended up
right.

**`main` (lines 250 to 310)**, step by step:
1. Read the command-line options (`--setup`, `--limit`, `--concurrency`, `--oracle`, `--yes`).
2. Make a folder name from the model: `openai/gpt-oss-20b` becomes `chinook_gpt-oss-20b`. The
   regex replaces characters Windows doesn't allow in folder names.
3. For each setup, work out which questions are still pending.
4. **Cost gate:** the lowest estimate is 1 call per question; the highest adds 3 repairs per
   `repair` question. Above 20 without `--yes`, print the estimate and stop.
5. Run every gold query once. These rows are the answer key. **They never go to the model.**
6. Build the `plain` schema and the two graphs.
7. `asyncio.run(run_all())`: one event loop for all setups, because the LLM client's network
   connections belong to the loop that created them.
8. Write `report.md`, print it, and exit with code 1 if any provider errors happened.

---

## 11. The safety layers, all in one place

An LLM-written query has to get through every layer:

| # | Layer | Where | What it stops |
|---|---|---|---|
| 1 | Tool call shape | `client.py` | prose, multiple answers, missing SQL |
| 2 | SQL guard | `sql_guard.py` | writes, DDL, multiple statements, unknown names |
| 3 | Read-only transaction | `connection.py` line 18 | any write, even if the guard missed it |
| 4 | Read-only role | `eval/chinook/initdb/02-readonly-role.sh` | writes, even with a different connection setting |
| 5 | Statement timeout, 5 s | `connection.py` line 32 | slow queries, enforced by Postgres |
| 6 | Wall-clock limit, 10 s | `nodes.py` line 118 | hangs where layer 5 doesn't fire |
| 7 | Row limit, 1,000 | `connection.py` line 34 | huge results |

The rule "the LLM is never the security boundary" means layers 3 to 7 hold **even if the model
is malicious and the guard has a bug**.

---

## 12. What the harness cannot do

These are honest limits. Each is a possible Phase 10 improvement.

1. **SQL that runs but answers the wrong question is not caught.** Repair only starts on an
   error, an empty result, or an all-NULL column. Your question 12 failed in all three setups
   for this reason: its SQL ran and returned rows, so nothing triggered a repair. (Long-term
   memory in Phase 10 is aimed at this.)
2. **The guard doesn't block risky functions** like `pg_sleep` or `pg_read_file`, or system
   tables like `pg_catalog`. The timeout and the read-only role still protect the database,
   but CLAUDE.md's Phase 3 asks for these checks.
3. **`SELECT ... INTO new_table` is not rejected by the guard.** sqlglot parses it as a
   `Select`, not a `Create`. The read-only transaction refuses it, so it is safe, but the guard
   rule is missing.
4. **Unqualified columns are checked loosely.** `SELECT name FROM customer JOIN track ...` is
   accepted if *either* table has `name`, even when the model meant the other one.
5. **The schema is read again for every question** (`retrieve_schema`), including the sample
   queries. Correct, but slower than caching it once.
6. **The result check is simple.** It doesn't know "how many" should return one row.

---

## 13. Try it and break it

Self-checks that need no LLM:

```powershell
uv run python -m backend.security.sql_guard     # guard rules
uv run python -m backend.graph.nodes            # error categories, history, result check
uv run python -m eval.chinook.scorer            # row comparison
uv run python -m backend.database.schema        # reflection on in-memory SQLite
uv run python -m backend.database.connection    # needs Chinook running
uv run python -m eval.chinook.run --oracle      # the whole eval pipeline, gold vs gold
```

Break it on purpose (change one thing, run, look, then undo it):

| Change | What you should see |
|---|---|
| In `questions.json`, change a `gold_sql` to give a different answer | `--oracle` still says 20/20 (gold vs gold), which shows oracle mode can't check gold correctness |
| In `scorer.py`, remove `round(..., 2)` | Questions with averages may start failing on tiny float differences |
| In `nodes.py`, move `suspicious_result` below `unknown_column` in `_CATEGORY_MATCHERS` | The self-check fails: an all-NULL result gets the wrong hint |
| In `sql_guard.py`, delete `exp.Delete` from `FORBIDDEN_EXPR` | The self-check fails; the read-only database would still refuse the delete |
| Set `MAX_REPAIR_ATTEMPTS = 0` in `nodes.py` | `repair` behaves like `no_repair` |
| Set `MODEL_NAME` to a name that doesn't exist | Every question is a provider error and none are saved |

Read what a run did:

```powershell
uv run python -c "import json; [print(r['id'], r['correct'], r['repairs'], r['error_category'], '|', r['pred']) for r in map(json.loads, open('data/eval/chinook_gpt-oss-20b/repair.jsonl'))]"
```

---

## 14. Glossary

| Word | Meaning |
|---|---|
| Harness | All the code around the LLM: prompt, schema, checks, execution, repair |
| Engine | SQLAlchemy's object that creates and pools database connections |
| Connection pool | A set of open connections that are reused instead of reopened |
| Reflection | Asking the database for its own tables and columns |
| Foreign key | A column that points at another table's primary key; it gives the join path |
| Structured output | Making the LLM answer in a fixed shape (here, a forced tool call) |
| Tool call | The LLM replying "call function X with these arguments" instead of with prose |
| AST / syntax tree | A query broken into a tree of parts (Select, Table, Column, ...) |
| CTE | `WITH name AS (...)`: a named sub-query used like a table |
| State | The shared dict that every graph node reads and updates |
| Node | One step of the graph: a function that returns the state keys it changes |
| Edge / conditional edge | A fixed next step / a next step chosen by a router |
| Execution accuracy | Correct if the predicted query returns the same rows as the gold query |
| Gold SQL | The known correct query for a question |
| Oracle mode | Running the gold SQL as the answer, to test the pipeline itself |
| Semaphore | A counter that lets only N tasks run at once |
| `.jsonl` | One JSON object per line, easy to append to and resume from |
| Temperature | How random the model's choices are; 0 means always the most likely |
