# Poplar Salt Article Knowledge-Graph Pipeline

Version: `1.1.0`

For upstream text normalization, translation, or semantic preprocessing, this pipeline works well with external agent‑based LLM tools.
We recommend using Codex, Claude, DeepSeek, or similar agent frameworks to:

generate consistent English/Chinese translations of source articles,

produce structured evidence packets before ingestion,

assist with condition‑oriented schema alignment,

reduce manual preprocessing workload.

These tools are optional; the pipeline remains fully deterministic and schema‑validated regardless of the upstream agent used.

This repository converts one source article at a time into one deterministic,
schema-validated JSON knowledge graph. The current extraction scope is poplar salt
and salinity research. The schemas remain condition-oriented and extensible rather
than encoding salt as a permanent top-level field.


## Guarantees

- One article has one stable `task_id` and one final JSON file.
- The controller owns discovery, IDs, state, retries, validation, logs and commits.
- Hermes processes only one article per invocation and receives no task tools.
- Extraction and semantic review are independent calls.
- A fallback strategy writes to an isolated directory; only `ACCEPT` is committed.
- Earlier strategies and accepted artifacts are never edited by a later patch.
- Final files conform to `config/poplar_salt_article_event.schema.v1.1.json`.

The model still performs scientific interpretation. Schema validity guarantees
machine readability and structural consistency, not infallible biological claims.

## Repository layout

```text
config/                  schemas, vocabulary, protocol, prompts and strategies
deploy/systemd/          optional user-service examples
examples/                example final JSONL record
article_pipeline.py      baseline one-article controller
preprocess_articles.py   source text to numbered evidence packets
compile_fact_ir.py       IR to final knowledge-graph compiler
strategy_pipeline.py     isolated fallback chain
finish_one.py            dispatch one unfinished task
import_strategy_candidate.py  validate/review/commit an external candidate
audit_all_outputs.py     read-only full-manifest structural audit
```

The following runtime directories are intentionally ignored by Git:
`inputs`, `prepared`, `state`, `facts`, `reviews`, `runs`, `strategy_runs`,
`incoming` and `outputs`.

## Requirements

- Python 3.10 or newer
- `jsonschema`
- Hermes CLI at `/home/ian/.hermes/bin/hermes`
- A configured local model endpoint used by Hermes

Install the Python dependency without modifying the repository:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Input convention

Place one UTF-8 text file per article under `inputs/articles/`. A DOI filename uses
the first underscore as the DOI slash, for example:

```text
inputs/articles/10.1111_j.1365-3040.2010.02118.x.txt
```

Full text is preferred. Abstract-only records are supported and receive conservative
evidence grades. References are removed during preprocessing when a recognizable
references heading exists.

## Initialize and process

```bash
python3 article_pipeline.py init --doi-list inputs/doi_order.txt
python3 article_pipeline.py status
python3 article_pipeline.py run-one
```

For automatic continuation, invoke exactly one task per process:

```bash
./run_finish_worker.sh
```

`flock` prevents overlapping workers. A scheduler may call this script repeatedly.
Do not enable both the baseline and finish timers at the same time.

## Fallback strategy model

The frozen baseline is S0. The repository includes isolated strategies for structural
repair, evidence reconstruction, conservative extraction, valid empty classification,
direct measurements and literal interventions. A strategy run is stored beneath:

```text
strategy_runs/<task_id>/<strategy_id>/
```

Only a candidate that passes JSON Schema validation, deterministic semantic lint,
independent Hermes review and final compilation is copied into `facts/`, `reviews/`
and `outputs/articles/`. New S6+ patches should be additive; never rewrite S0–S5 to
solve a new exception.

Run one explicit strategy:

```bash
python3 strategy_pipeline.py \
  --task-id PSKG-2026-PN-SALT-WAVE01-A001 \
  --strategy S5_DIRECT_MEASUREMENTS
```

An external candidate, including one produced by Codex CLI, must pass the same gate:

```bash
python3 import_strategy_candidate.py \
  --task-id PSKG-2026-PN-SALT-WAVE01-A001 \
  --strategy-id S6_EXTERNAL \
  --candidate incoming/candidate.json
```

## Outputs and validation

The machine-learning input is:

```text
outputs/articles/*.json
```

Use `article.paper_id` as the stable article/task identifier. Run the full read-only
audit after a batch completes:

```bash
python3 audit_all_outputs.py
python3 -m unittest -v test_fact_compiler.py
```

The audit checks manifest acceptance, IR schema, final schema, independent review and
task association. Zero-fact outputs are valid only after the dedicated no-eligible-
facts review accepts them.

## Deployment

The repository is self-contained except for runtime data. Clone or copy it to the
desired application directory, then create runtime directories:

```bash
mkdir -p inputs/articles prepared state facts reviews runs strategy_runs incoming outputs/articles
chmod +x run_article_worker.sh run_finish_worker.sh
```

The systemd files are examples based on `/home/ian/apps/poplar-salt-kg-pipeline`.
Adjust `WorkingDirectory` and `ExecStart` when installing under another path such as
`/home/ian/APPS/poplar-salt-kg-pipeline`. Keep timers disabled until input data and
Hermes configuration have been verified.

## Versioning policy

- Schema, vocabulary and extraction protocol versions are explicit in filenames.
- Scientific behavior changes require a new prompt or strategy file.
- Exception handling is appended as a new strategy instead of modifying accepted
  historical behavior.
- Runtime artifacts are never committed to this source repository.

