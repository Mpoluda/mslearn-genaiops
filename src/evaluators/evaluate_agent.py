"""
Complete Cloud Evaluation Script for Trail Guide Agent

Runs the full evaluation pipeline:
1. Uploads evaluation dataset to Microsoft Foundry
2. Creates evaluation definition with quality evaluators
3. Runs evaluation and polls for completion
4. Retrieves and displays results

Evaluates: Intent Resolution, Relevance, and Groundedness
"""

import json
import math
import os
import sys
import time
from pathlib import Path
from dotenv import load_dotenv
from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient
from openai.types.eval_create_params import DataSourceConfigCustom
from openai.types.evals.create_eval_jsonl_run_data_source_param import (
    CreateEvalJSONLRunDataSourceParam,
    SourceFileID,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")

endpoint              = os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
model_deployment_name = os.environ.get("MODEL_NAME", "gpt-4.1-mini")
dataset_name = os.environ.get("EVALUATION_DATASET_NAME", "trail-guide-evaluation-dataset")
dataset_version = os.environ.get("EVALUATION_DATASET_VERSION", "1")

def repository_path(value: str) -> Path:
    """Resolve relative paths from the repository root."""
    path = Path(value)
    return path if path.is_absolute() else REPO_ROOT / path


DATASET_FILE = repository_path(
    os.environ.get("EVALUATION_DATASET_FILE", "data/trail_guide_evaluation_dataset.jsonl")
)
RESULTS_FILE = repository_path(
    os.environ.get("EVALUATION_RESULTS_FILE", "evaluation_results.txt")
)
RAW_RESULTS_FILE = RESULTS_FILE.with_suffix(".json")
RUN_STATE_FILE = RESULTS_FILE.with_name(f"{RESULTS_FILE.stem}-run.json")
SUMMARY_WRITTEN = False

if not endpoint:
    print("ERROR: AZURE_AI_PROJECT_ENDPOINT is not set.")
    print("       Add it to your .env file and try again.")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Azure clients
# ---------------------------------------------------------------------------

# AIProjectClient connects to your Azure AI Foundry project
project_client = AIProjectClient(
    endpoint=endpoint,
    credential=DefaultAzureCredential(),
)

# The OpenAI-compatible client exposes the Evals API
client = project_client.get_openai_client()


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def section(title: str) -> None:
    """Print a clearly visible section header to make the log easy to skim."""
    print(f"\n{'=' * 80}")
    print(f"{title}")
    print(f"{'=' * 80}")


# ---------------------------------------------------------------------------
# Step 1 – Upload the evaluation dataset
# ---------------------------------------------------------------------------

def upload_dataset() -> str:
    """
    Upload the JSONL evaluation dataset to Azure AI Foundry and return its ID.

    The dataset is a list of JSON objects, each containing:
      - query        : the user question sent to the agent
      - response     : the agent's answer
      - ground_truth : the expected correct answer (used by some evaluators)
    """
    section("Step 1: Uploading evaluation dataset")

    dataset_path = DATASET_FILE

    if not dataset_path.exists():
        raise FileNotFoundError(
            f"Dataset not found at {dataset_path}.\n"
            "Make sure you are running the script from the repository root."
        )

    record_count = 0
    with dataset_path.open(encoding="utf-8") as dataset_file:
        for line_number, line in enumerate(dataset_file, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict) or any(
                not isinstance(record.get(field), str)
                for field in ("query", "response", "ground_truth")
            ):
                raise ValueError(f"Invalid dataset record on line {line_number}.")
            record_count += 1
    if record_count == 0:
        raise ValueError("Evaluation dataset is empty.")

    print(f"\nDataset: {dataset_path.name} ({record_count} records)")
    print("Uploading...")

    try:
        data_id = project_client.datasets.upload_file(
            name=dataset_name,
            version=dataset_version,
            file_path=str(dataset_path),
        ).id
        print(f"\n✓ Dataset uploaded successfully")

    except Exception as upload_error:
        # If this version was already uploaded in a previous run, reuse it.
        # Foundry does not allow uploading the same name+version twice.
        if "already exists" in str(upload_error):
            print(f"\n  Dataset version {dataset_version} already exists in Foundry.")
            print(f"  Retrieving existing dataset ID...")
            dataset_obj = project_client.datasets.get(name=dataset_name, version=dataset_version)
            data_id = dataset_obj.id
            print(f"  ✓ Using existing dataset")
        else:
            # Any other upload error is unexpected — re-raise so main() catches it
            raise

    print(f"  Dataset ID: {data_id}")
    return data_id


# ---------------------------------------------------------------------------
# Step 2 – Create the evaluation definition
# ---------------------------------------------------------------------------

def create_evaluation_definition():
    """
    Register an evaluation definition in Foundry.

    This tells the platform:
      - What data schema to expect (query / response / ground_truth)
      - Which built-in evaluators to run and how to map dataset fields to them

    Returns the evaluation object (its ID is needed in later steps).
    """
    section("Step 2: Creating evaluation definition")

    print(f"\nConfiguration:")
    print(f"  Judge Model: {model_deployment_name}")
    print(f"  Evaluators: Intent Resolution, Relevance, Groundedness")

    # Tell Foundry the shape of each record in the dataset
    data_source_config = DataSourceConfigCustom(
        type="custom",
        item_schema={
            "type": "object",
            "properties": {
                "query":        {"type": "string"},
                "response":     {"type": "string"},
                "ground_truth": {"type": "string"},
            },
            "required": ["query", "response", "ground_truth"],
        },
    )

    # Each entry names a built-in evaluator and maps dataset columns to its
    # expected parameters using the {{item.<column>}} template syntax.
    testing_criteria = [
        {
            "type": "azure_ai_evaluator",
            "name": "intent_resolution",
            "evaluator_name": "builtin.intent_resolution",
            "initialization_parameters": {"deployment_name": model_deployment_name},
            "data_mapping": {
                "query":    "{{item.query}}",
                "response": "{{item.response}}",
            },
        },
        {
            "type": "azure_ai_evaluator",
            "name": "relevance",
            "evaluator_name": "builtin.relevance",
            "initialization_parameters": {"deployment_name": model_deployment_name},
            "data_mapping": {
                "query":    "{{item.query}}",
                "response": "{{item.response}}",
            },
        },
        {
            "type": "azure_ai_evaluator",
            "name": "groundedness",
            "evaluator_name": "builtin.groundedness",
            "initialization_parameters": {"deployment_name": model_deployment_name},
            "data_mapping": {
                "query":    "{{item.query}}",
                "response": "{{item.response}}",
                "context":  "{{item.ground_truth}}",
            },
        },
    ]

    print("\nCreating evaluation...")
    eval_object = client.evals.create(
        name=f"Trail Guide Quality Evaluation - {dataset_name}",
        data_source_config=data_source_config,
        testing_criteria=testing_criteria,
    )

    print(f"\n✓ Evaluation definition created")
    print(f"  Evaluation ID: {eval_object.id}")
    return eval_object


# ---------------------------------------------------------------------------
# Step 3 – Start the evaluation run
# ---------------------------------------------------------------------------

def run_evaluation(eval_object, data_id):
    """
    Start a cloud evaluation run that scores every record in the dataset.

    The run is asynchronous — Foundry processes items in parallel in the cloud.
    We get a run object immediately; its status starts as 'queued' or 'running'.
    """
    section("Step 3: Running cloud evaluation")

    eval_run = client.evals.runs.create(
        eval_id=eval_object.id,
        name=f"{dataset_name}-eval",
        data_source=CreateEvalJSONLRunDataSourceParam(
            type="jsonl",
            source=SourceFileID(
                type="file_id",
                id=data_id,
            ),
        ),
    )

    print(f"\n✓ Evaluation run started")
    print(f"  Run ID: {eval_run.id}")
    print(f"  Status: {eval_run.status}")
    state = {
        "eval_id": eval_object.id,
        "run_id": eval_run.id,
        "dataset_name": dataset_name,
        "dataset_version": dataset_version,
        "dataset_file": str(DATASET_FILE),
        "judge_model": model_deployment_name,
    }
    RUN_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  Run identifiers saved to: {RUN_STATE_FILE}")
    print("\nProcessing time depends on dataset size, capacity, and quota.")
    print("Keep the terminal open. If interrupted, retain the saved run identifiers.")
    return eval_run


# ---------------------------------------------------------------------------
# Step 4 – Poll until the run finishes
# ---------------------------------------------------------------------------

def poll_for_results(eval_object, eval_run):
    """
    Repeatedly check the run status every 10 seconds until it is 'completed'.

    Returns the final run object (which contains the report URL and results).
    Exits with code 1 if the run fails so CI pipelines surface the error.
    """
    section("Step 4: Polling for completion")

    start_time = time.time()
    while True:
        run = client.evals.runs.retrieve(
            run_id=eval_run.id,
            eval_id=eval_object.id,
        )

        elapsed = int(time.time() - start_time)

        if run.status == "completed":
            print(f"\n\n✓ Evaluation completed in {elapsed} seconds")
            break
        elif run.status in {"failed", "canceled", "cancelled"}:
            # Raise so main() catches it, writes RESULTS_FILE, then exits
            error_detail = getattr(run, "error", None) or "No additional details available."
            raise RuntimeError(
                f"Evaluation run ended with status {run.status} after {elapsed}s.\n"
                f"  Eval ID : {eval_object.id}\n"
                f"  Run ID  : {eval_run.id}\n"
                f"  Error   : {error_detail}\n"
                f"  To inspect: open Azure AI Foundry portal > Evaluations"
            )
        else:
            # Overwrite the same line so the terminal isn't flooded
            print(f"  [{elapsed}s] Status: {run.status}", end="\r", flush=True)
            time.sleep(10)

    return run


# ---------------------------------------------------------------------------
# Step 5 – Collect scores and save results
# ---------------------------------------------------------------------------

def retrieve_and_display_results(eval_object, run):
    """
    Fetch per-item evaluator outputs, compute aggregate statistics, print a
    human-readable summary, and write the same summary to RESULTS_FILE.

    Scores are on a 1-5 scale; a score >= 3 is considered a pass.

    The written file is intended to be committed to the branch so the
    GitHub Actions workflow can read it without re-running the evaluation.

    Returns the raw list of output items for any further inspection.
    """
    global SUMMARY_WRITTEN
    section("Step 5: Retrieving results")

    print(f"\nEvaluation Summary")

    # Retrieve every scored item from the run
    output_items = list(
        client.evals.runs.output_items.list(
            run_id=run.id,
            eval_id=eval_object.id,
        )
    )

    # Persist every item, including evaluator reasoning, before aggregation.
    raw_items = [
        item if isinstance(item, dict) else item.model_dump(mode="json")
        for item in output_items
    ]
    RAW_RESULTS_FILE.write_text(
        json.dumps(
            {
                "eval_id": eval_object.id,
                "run_id": run.id,
                "dataset_name": dataset_name,
                "dataset_version": dataset_version,
                "judge_model": model_deployment_name,
                "report_url": getattr(run, "report_url", None),
                "items": raw_items,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"  Detailed results saved to: {RAW_RESULTS_FILE}")

    def valid_results(item):
        valid = {}
        for result in getattr(item, "results", None) or []:
            if isinstance(result, dict):
                metric = result.get("metric") or result.get("name")
                value = result.get("score")
                status = result.get("status")
            else:
                metric = getattr(result, "metric", None) or getattr(result, "name", None)
                value = getattr(result, "score", None)
                status = getattr(result, "status", None)
            if (
                metric in {"intent_resolution", "relevance", "groundedness"}
                and status not in {"error", "failed", "canceled", "cancelled"}
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and 1 <= value <= 5
            ):
                valid[metric] = float(value)
        return valid

    valid_by_item = [valid_results(item) for item in output_items]
    scored_items = [
        item for item, values in zip(output_items, valid_by_item)
        if len(values) == 3 and getattr(item, "status", None) not in {"error", "failed"}
    ]
    errored_items = [
        item for item, values in zip(output_items, valid_by_item)
        if len(values) != 3 or getattr(item, "status", None) in {"error", "failed"}
    ]
    if errored_items:
        print(f"\\n  {len(errored_items)} item(s) lack a complete set of valid scores.")
        print("  Inspect individual evaluator errors in the detailed JSON.")

    # Collect individual scores grouped by metric name
    scores: dict[str, list[float]] = {
        "intent_resolution": [],
        "relevance":         [],
        "groundedness":      [],
    }

    # Keep valid scores from partially evaluated items in metric aggregates.
    for values in valid_by_item:
        for metric, value in values.items():
            scores[metric].append(value)

    # --- Build summary text (printed to console and written to file) ---
    # Everything written to `lines` ends up both on screen and in the file,
    # so the file always has useful content regardless of whether scores loaded.

    metric_labels = {
        "intent_resolution": "Intent Resolution",
        "relevance":         "Relevance        ",
        "groundedness":      "Groundedness     ",
    }

    lines = [
        "=" * 80,
        " Trail Guide Agent - Evaluation Results",
        "=" * 80,
        f"\n  Eval ID      : {eval_object.id}",
        f"  Run ID       : {run.id}",
        f"  Dataset      : {dataset_name} (v{dataset_version})",
        f"  Judge model  : {model_deployment_name}",
        f"  Total items  : {len(output_items)}",
        f"  Incomplete items: {len(errored_items)}",
        f"  Fully scored items: {len(scored_items)}",
        "\nAverage Scores (1-5 scale, threshold: 3)",
    ]

    any_scores = False
    pass_lines = ["\nPass Rates (score >= 3)"]

    for key, label in metric_labels.items():
        values = scores[key]
        if values:
            any_scores = True
            avg  = sum(values) / len(values)
            rate = sum(1 for v in values if v >= 3) / len(values) * 100
            lines.append(f"  {label}: {avg:.2f} (n={len(values)})")
            coverage = len(values) / len(output_items) * 100 if output_items else 0
            lines.append(f"    Coverage: {len(values)}/{len(output_items)} ({coverage:.1f}%)")
            pass_lines.append(f"  {label}: {rate:.1f}%")

    if not any_scores:
        # Scores missing — the evaluation may have completed but returned no
        # results. Open the Foundry evaluation to inspect the run.
        lines.append("  No scores returned — open Azure AI Foundry portal > Evaluations for details.")
        pass_lines.append("  No scores returned.")

    lines.extend(pass_lines)
    report_url = getattr(run, "report_url", None)
    if report_url:
        lines.append(f"\nReport URL: {report_url}")
    summary = "\n".join(lines)

    print(summary)

    # Save the summary for local review and GitHub Actions.
    RESULTS_FILE.write_text(summary, encoding="utf-8")
    SUMMARY_WRITTEN = True
    print(f"\n  Results saved to {RESULTS_FILE}")
    print("  Review the summary and detailed JSON before committing results.")

    # Emit report_url as a GitHub Actions step output when running in CI
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output and report_url:
        with open(github_output, "a", encoding="utf-8") as gh_out:
            gh_out.write(f"report_url={report_url}\n")
        print(f"  GitHub Actions output set: report_url={report_url}")

    expected_items = sum(
        1 for line in DATASET_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    incomplete_metrics = {
        metric: len(values) for metric, values in scores.items()
        if len(values) != expected_items
    }
    if len(output_items) != expected_items or errored_items or incomplete_metrics:
        raise RuntimeError(
            f"Evaluation coverage is incomplete: expected {expected_items} items; "
            f"fully scored {len(scored_items)}; metric counts {incomplete_metrics}. "
            f"Inspect {RAW_RESULTS_FILE}. Valid scores and the summary were saved."
        )

    return output_items


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    """Orchestrate the full evaluation pipeline step by step."""
    RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    section(" Trail Guide Agent - Cloud Evaluation")
    print(f"\nConfiguration:")
    print(f"  Project: {endpoint}")
    print(f"  Model:   {model_deployment_name}")
    print(f"  Dataset: {dataset_name} (v{dataset_version})")
    print(f"  File:    {DATASET_FILE}")
    print(f"  Results: {RESULTS_FILE}")

    try:
        data_id     = upload_dataset()                          # Step 1
        eval_object = create_evaluation_definition()            # Step 2
        eval_run    = run_evaluation(eval_object, data_id)      # Step 3
        run         = poll_for_results(eval_object, eval_run)   # Step 4
        retrieve_and_display_results(eval_object, run)          # Step 5

        section("Cloud evaluation complete")
        print(f"\nNext steps:")
        print(f"  1. Review detailed results in Azure AI Foundry portal")
        print(f"  2. Analyze patterns in successful and failed evaluations")
        print(f"  3. Commit {RESULTS_FILE} and push so the PR workflow can use it")

    except Exception as e:
        error_message = (
            f"{'=' * 80}\n"
            f" Trail Guide Agent - Evaluation FAILED\n"
            f"{'=' * 80}\n"
            f"\nError: {e}\n"
            f"\nTroubleshooting:\n"
            f"  - Verify AZURE_AI_PROJECT_ENDPOINT in .env file\n"
            f"  - Check Azure credentials: az login\n"
            f"  - Ensure judge deployment {model_deployment_name} exists and is accessible\n"
            f"  - Ensure the caller has Foundry User access at the AI account scope\n"
            f"  - If you just ran azd up, wait 1-2 minutes for role propagation and retry once\n"
        )
        print(error_message)
        # Write the error to the results file so it's never left empty
        if SUMMARY_WRITTEN:
            with RESULTS_FILE.open("a", encoding="utf-8") as results_file:
                results_file.write("\n\n" + error_message)
        else:
            RESULTS_FILE.write_text(error_message, encoding="utf-8")
        sys.exit(1)


if __name__ == "__main__":
    main()


