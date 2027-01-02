"""Audit saved evaluation outputs and prepare a retry dataset; no cloud calls."""

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path


METRICS = ("intent_resolution", "relevance", "groundedness")
FIELDS = ("query", "response", "ground_truth")


def valid_score(result):
    value = result.get("score")
    if result.get("status") in {"error", "failed", "canceled", "cancelled"}:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 1 <= value <= 5 else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", default="evaluation_results.json")
    parser.add_argument("--output-dir", default="experiments/automated")
    parser.add_argument("--retry-file", default="data/trail_guide_evaluation_retry.jsonl")
    args = parser.parse_args()
    source = Path(args.results)
    output = Path(args.output_dir)
    retry_file = Path(args.retry_file)
    data = json.loads(source.read_text(encoding="utf-8"))
    items = data["items"]
    if not items:
        raise ValueError("Saved evaluation contains no items.")
    output.mkdir(parents=True, exist_ok=True)
    retry_file.parent.mkdir(parents=True, exist_ok=True)
    audit_rows, retry_records, retry_map = [], [], []
    metric_scores = {metric: [] for metric in METRICS}

    for item in items:
        record = item.get("datasource_item")
        if not isinstance(record, dict) or any(not isinstance(record.get(f), str) for f in FIELDS):
            raise ValueError(f"Item {item.get('id')} has no usable source record.")
        by_metric = {}
        for result in item.get("results") or []:
            metric = result.get("metric") or result.get("name")
            if metric in METRICS:
                if metric in by_metric:
                    raise ValueError(f"Duplicate metric {metric} in item {item.get('id')}.")
                by_metric[metric] = result
        missing = []
        for metric in METRICS:
            result = by_metric.get(metric, {})
            score = valid_score(result)
            error = (result.get("sample") or {}).get("error") or result.get("error") or {}
            message = error.get("message", "") if isinstance(error, dict) else str(error)
            if score is None:
                missing.append(metric)
                if not message:
                    message = "Missing or invalid numeric score."
            else:
                metric_scores[metric].append(score)
            audit_rows.append({
                "item_id": item.get("id"),
                "datasource_item_id": item.get("datasource_item_id"),
                "query": record["query"],
                "metric": metric,
                "status": result.get("status", "missing"),
                "score": score,
                "error": message,
                "reason": result.get("reason") or "",
            })
        if missing:
            retry_records.append({field: record[field] for field in FIELDS})
            retry_map.append({
                "retry_index": len(retry_records) - 1,
                "original_item_id": item.get("id"),
                "original_datasource_item_id": item.get("datasource_item_id"),
                "missing_metrics": missing,
                "query": record["query"],
            })

    fieldnames = ["item_id", "datasource_item_id", "query", "metric", "status", "score", "error", "reason"]
    for filename, rows in (
        ("evaluation-audit.csv", audit_rows),
        ("evaluation-errors.csv", [row for row in audit_rows if row["score"] is None]),
        ("evaluation-below-five.csv", [row for row in audit_rows if row["score"] is not None and row["score"] < 5]),
    ):
        with (output / filename).open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    retry_file.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in retry_records),
        encoding="utf-8",
    )
    (output / "evaluation-retry-map.json").write_text(
        json.dumps({"source_results": str(source), "source_eval_id": data["eval_id"],
                    "source_run_id": data["run_id"], "items": retry_map}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    lines = [
        "Saved evaluation coverage audit",
        f"Eval ID: {data['eval_id']}",
        f"Run ID: {data['run_id']}",
        f"Judge model: {data.get('judge_model')}",
        f"Total items: {len(items)}",
        f"Fully scored items: {len(items) - len(retry_records)}",
        f"Incomplete items: {len(retry_records)}",
        f"Missing/invalid metric scores: {sum(row['score'] is None for row in audit_rows)}",
        "",
        "Metric | Scores | Coverage | Mean | Pass rate among valid scores",
    ]
    for metric, values in metric_scores.items():
        mean = f"{sum(values) / len(values):.2f}" if values else "N/A"
        passed = f"{sum(v >= 3 for v in values) / len(values) * 100:.1f}%" if values else "N/A"
        lines.append(f"{metric} | {len(values)}/{len(items)} | {len(values)/len(items)*100:.2f}% | {mean} | {passed}")
        lines.append(f"  Score distribution: {dict(sorted(Counter(values).items()))}")
    lines.extend(["", "Items prepared for retry:"])
    for entry in retry_map:
        lines.append(f"  Item {entry['original_item_id']}: {', '.join(entry['missing_metrics'])}; {entry['query']}")
    lines.append(f"\nRetry dataset: {retry_file} ({len(retry_records)} records)")
    summary = "\n".join(lines)
    (output / "evaluation-coverage.txt").write_text(summary, encoding="utf-8")
    print(summary)
    print(f"\nAudit files saved to: {output}")
    print("No cloud evaluation was started.")


if __name__ == "__main__":
    main()
