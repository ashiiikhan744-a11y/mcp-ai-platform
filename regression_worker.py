import json
import logging
import os
import sys
import time
import traceback
import boto3

ddb = boto3.resource("dynamodb")
debug_table = ddb.Table("regression-debug")

def debug_log(message):

    try:
        debug_table.put_item(
            Item={
                "id": str(time.time()),
                "message": str(message)
            }
        )
    except Exception as e:
        print("DEBUG LOG FAILED:", str(e), flush=True)

_root = os.path.dirname(os.path.abspath(__file__))
for _p in (_root, os.path.abspath(os.path.join(_root, ".."))):
    if os.path.isdir(os.path.join(_p, "agents_common")):
        sys.path.insert(0, _p)
        break
else:
    sys.path.insert(0, _root)

import urllib3
from bedrock_agentcore import BedrockAgentCoreApp

app = BedrockAgentCoreApp()

from agents_common.baseline_dynamo import baseline_key, delete_baseline, get_baseline, put_baseline
from agents_common.datadog_query import latest_window, query_scalar_avg
from agents_common.otel_setup import init_otel
from agents_common.regression_compare import evaluate_regression
from agents_common.thresholds import load_threshold_config

logger = logging.getLogger()
logger.setLevel(logging.INFO)

http = urllib3.PoolManager()
_tracer = init_otel(os.environ.get("OTEL_SERVICE_NAME", "regression-worker"))


def _speedcurve_metrics():
    p = os.environ.get("SPEEDCURVE_METRIC_PREFIX", "speedcurve")
    return [f"{p}.lcp", f"{p}.cls", f"{p}.tti"]


def _k6_metrics():
    raw = os.environ.get("K6_METRIC_NAMES", "")
    if not raw.strip():
        return []
    return [m.strip() for m in raw.split(",") if m.strip()]


def _tag_suffix():
    return "{*}"


def _fetch_current_metrics():
    site = os.environ.get("DATADOG_SITE", "datadoghq.com")
    api = os.environ.get("DATADOG_API_KEY")
    app = os.environ.get("DATADOG_APP_KEY")
    if not api or not app:
        raise ValueError("DATADOG_API_KEY and DATADOG_APP_KEY are required")

    from_ts, to_ts = latest_window()
    tag = _tag_suffix()
    out = {}
    errors = []

    for m in _speedcurve_metrics():
        q = f"avg:{m}{tag}"
        val, err = query_scalar_avg(http, site, api, app, q, from_ts, to_ts)
        if val is not None:
            out[m] = val
        else:
            errors.append(f"{m}:{err}")

    for m in _k6_metrics():
        q = f"avg:{m}{tag}"
        val, err = query_scalar_avg(http, site, api, app, q, from_ts, to_ts)
        if val is not None:
            out[m] = val
        else:
            errors.append(f"{m}:{err}")

    return out, errors, from_ts, to_ts


# ==========================================================
# ORIGINAL LOGIC — now correctly named lambda_handler
# ==========================================================
def lambda_handler(event, context):
    debug_log("TEST ENTRY")

    debug_log("LAMBDA HANDLER STARTED")

    debug_log(json.dumps(event))
    print("==================================", flush=True)
    print("=== REGRESSION WORKER STARTED ===", flush=True)
    print("==================================", flush=True)

    print("Incoming Event:", flush=True)
    print(json.dumps(event), flush=True)
    print("Incoming Event:", json.dumps(event))

    repo = event.get("repo_full_name") or os.environ.get("DEFAULT_REPO_FULL_NAME", "unknown/unknown")
    ref = event.get("ref") or os.environ.get("DEFAULT_REF", "main")
    head = event.get("head_sha") or ""
    action = (event.get("action") or "").lower()

    repo_k = baseline_key(repo, ref)

    if action == "promote_baseline":
        delete_baseline(repo_k)
        return {
            "passed": True,
            "regression": False,
            "message": "baseline_cleared_next_run_will_seed",
            "repo_key": repo_k,
        }

    config = load_threshold_config()

    # ----------------------------------------------------------
    # FETCH REAL DATADOG METRICS
    # ----------------------------------------------------------
    try:
        debug_log("FETCHING DATADOG METRICS")
        current, dd_errors, from_ts, to_ts = _fetch_current_metrics()
        debug_log("DATADOG FETCH COMPLETE")

        debug_log(json.dumps(current))
    except Exception as e:
        return {"passed": False, "error": str(e), "regression": False}

    # ----------------------------------------------------------
    # FORCE REGRESSION OVERRIDE
    # ----------------------------------------------------------
    if event.get("force_regression"):
        fake = event.get("fake_metrics", {})
        if fake:
            current.update(fake)
            logger.info("FORCE_REGRESSION active — overriding metrics with fake values")

    if not current:
        return {
            "passed": False,
            "regression": False,
            "error": "no_metrics_from_datadog",
            "datadog_errors": dd_errors,
        }

    try:
        debug_log("LOADING BASELINE")
        row = get_baseline(repo_k)
        debug_log("BASELINE LOADED")
    except ValueError as e:
        return {"passed": False, "regression": False, "error": str(e)}

    if not row:
        put_baseline(repo_k, current, head, {"window": [from_ts, to_ts]})
        return {
            "passed": True,
            "regression": False,
            "baseline_seeded": True,
            "repo_key": repo_k,
            "metrics": current,
            "datadog_warnings": dd_errors,
        }

    baseline_metrics = row.get("baseline_metrics") or {}
    if isinstance(baseline_metrics, str):
        baseline_metrics = json.loads(baseline_metrics)

    if _tracer:
        with _tracer.start_as_current_span("regression.evaluate"):
            eval_result = evaluate_regression(baseline_metrics, current, config)
    else:
        debug_log("BEFORE EVALUATE")
        eval_result = evaluate_regression(baseline_metrics, current, config)
        debug_log("AFTER EVALUATE")
        debug_log(json.dumps(eval_result))

    out = {
        "passed": not eval_result["regression"],
        "regression": eval_result["regression"],
        "severity": eval_result.get("severity"),
        "reasons": eval_result.get("reasons", []),
        "metrics_delta": eval_result.get("metrics_delta", {}),
        "current_metrics": current,
        "baseline_metrics": baseline_metrics,
        "baseline_run_id": row.get("head_sha", ""),
        "current_run_id": head,
        "repo_key": repo_k,
        "datadog_warnings": dd_errors,
        "query_window": {"from": from_ts, "to": to_ts},
    }
    

    # ----------------------------------------------------------
    # RCA INTEGRATION — ONLY IF REGRESSION DETECTED
    # ----------------------------------------------------------
    if eval_result["regression"]:
        debug_log("BEFORE RCA")
        import boto3
        lambda_client = boto3.client("lambda")

        rca_payload = {
            "repo_full_name": repo,
            "base_sha": row.get("head_sha", ""),
            "head_sha": head,
            "files": [],
            "regression_context": {
                "regression": eval_result["regression"],
                "metrics_delta": eval_result.get("metrics_delta", {}),
                "severity": eval_result.get("severity"),
                "reasons": eval_result.get("reasons", []),
            },
        }

        rca_response = lambda_client.invoke(
            FunctionName=os.environ.get("RCA_LAMBDA_NAME", "rca-worker"),
            InvocationType="RequestResponse",
            Payload=json.dumps(rca_payload),
        )

        rca_output = json.loads(rca_response["Payload"].read())
        out["rca"] = rca_output
        debug_log("AFTER RCA")

    debug_log("FINAL RESULT")
    debug_log(json.dumps(out))
    print(json.dumps(out))
    print("FINAL REGRESSION RESULT:", flush=True)
    print(json.dumps(out), flush=True)
    return out




@app.entrypoint
def invoke(payload):

    print("ENTRYPOINT HIT", flush=True)

    print("==================================", flush=True)
    print("=== REGRESSION ENTRYPOINT STARTED ===", flush=True)
    print("==================================", flush=True)

    print("PAYLOAD RECEIVED:", flush=True)
    print(json.dumps(payload), flush=True)

    try:

        print("Calling lambda_handler...", flush=True)

        result = lambda_handler(payload, None)

        print("LAMBDA HANDLER FINISHED", flush=True)

        print("FINAL RESULT:", flush=True)
        print(json.dumps(result), flush=True)

        print("==================================", flush=True)
        print("=== REGRESSION ENTRYPOINT FINISHED ===", flush=True)
        print("==================================", flush=True)

        return result

    except Exception as e:

        print("REGRESSION RUNTIME ERROR:", flush=True)
        print(str(e), flush=True)

        raise

if __name__ == "__main__":

    print("Starting Regression Runtime...", flush=True)

    app.run()