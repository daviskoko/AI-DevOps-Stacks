import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import logging
import time
import uuid
from collections import deque

import requests
from jsonschema import validate as jsonschema_validate, ValidationError

import audit
import metrics as agent_metrics
from notifier import notify
from executor import execute_action

# Log level is configurable; INFO for normal operation, WARNING for fallback
# behavior, ERROR for failures.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("agent")

# ---------------------------------------------------------------------------
# Configuration -- everything below is tunable via environment variables.
# ---------------------------------------------------------------------------
PROMETHEUS_API = os.getenv("PROMETHEUS_API")
HAYSTACK_API = os.getenv("HAYSTACK_API")
HAYSTACK_API_KEY = os.getenv("HAYSTACK_API_KEY")
AI_PROVIDER = os.getenv("AI_PROVIDER", "openai").lower()

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
# 'gemini-pro' / 'gemini-1.0-pro' were removed by Google, and 'gemini-2.0-flash'
# was shut down 2026-06-01. 'gemini-2.5-flash' is current but is itself
# scheduled to sunset 2026-10-16; its successor is 'gemini-3.5-flash', which
# requires the newer `google-genai` SDK rather than the legacy
# `google-generativeai` used here. Override with GEMINI_MODEL when migrating.
# Model list: https://ai.google.dev/gemini-api/docs/models
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

# Seconds between polling cycles.
POLL_INTERVAL_SECONDS = float(os.getenv("POLL_INTERVAL_SECONDS", "30"))
# Hysteresis: the same scaling action must be recommended this many consecutive
# cycles before it is actually executed (guards against flapping on noisy
# metrics that oscillate around a threshold).
CONFIRM_CYCLES = max(int(os.getenv("CONFIRM_CYCLES", "2")), 1)
# How many past decisions to keep in memory (for hysteresis + LLM context).
DECISION_HISTORY_SIZE = max(int(os.getenv("DECISION_HISTORY_SIZE", "5")), CONFIRM_CYCLES)
# After a scaling action executes, no further scaling action runs for this long
# regardless of what the LLM recommends.
SCALING_COOLDOWN_SECONDS = float(os.getenv("SCALING_COOLDOWN_SECONDS", "300"))
# LLM decisions below this confidence are downgraded to "no action".
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "0.6"))
# Upper bound on how often a "nothing changed" Slack heartbeat is sent.
SLACK_HEARTBEAT_SECONDS = float(os.getenv("SLACK_HEARTBEAT_SECONDS", "3600"))
# Max attempts for each network call (metrics fetch, LLM call).
MAX_RETRIES = max(int(os.getenv("MAX_RETRIES", "3")), 1)

VALID_ACTIONS = ("scale_up", "scale_down", "ok")

# Explicit schema the LLM output is validated against before it can drive an
# action. A validation failure is never an implicit go-ahead: it becomes
# "ok, no action" plus a logged warning.
DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(VALID_ACTIONS)},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string"},
    },
    "required": ["action", "confidence", "reasoning"],
}

SYSTEM_GUIDANCE = (
    "You are an autoscaling decision engine. Given the current metrics and the "
    "recent decision history, decide whether to scale up, scale down, or take "
    "no action. Respond with ONLY a JSON object matching this schema: "
    '{"action": "scale_up" | "scale_down" | "ok", "confidence": <number 0-1>, '
    '"reasoning": <short string>}. Use "ok" when metrics are within normal '
    "range. Set confidence to reflect how clear the signal is, and be "
    'conservative (low confidence) when the metrics data_source is "simulated".'
)

# ---------------------------------------------------------------------------
# Provider client initialisation
# ---------------------------------------------------------------------------
if AI_PROVIDER == "gemini":
    import google.generativeai as genai

    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    _gemini_model = genai.GenerativeModel(GEMINI_MODEL)
elif AI_PROVIDER == "openai":
    from openai import OpenAI

    _openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
else:
    raise ValueError(f"Unsupported AI provider: {AI_PROVIDER}")

ACTIVE_MODEL = GEMINI_MODEL if AI_PROVIDER == "gemini" else OPENAI_MODEL


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def retry_with_backoff(fn, *, what, max_attempts=MAX_RETRIES, base_delay=1.0):
    """Call ``fn`` up to ``max_attempts`` times with exponential backoff.

    Re-raises the last exception if every attempt fails. Deliberately broad:
    Prometheus/Haystack/LLM-provider calls raise a wide range of transient
    errors (timeouts, rate limits, connection resets) and the caller decides
    how to degrade.
    """
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised below after retries
            last_exc = exc
            if attempt == max_attempts:
                break
            delay = base_delay * (2 ** (attempt - 1))
            logger.warning(
                "%s failed (attempt %d/%d): %s; retrying in %.1fs",
                what,
                attempt,
                max_attempts,
                exc,
                delay,
            )
            time.sleep(delay)
    raise last_exc


def get_metrics():
    """Fetch the metrics context from Haystack, with retry/backoff."""
    headers = {"X-API-Key": HAYSTACK_API_KEY} if HAYSTACK_API_KEY else {}

    def _call():
        res = requests.get(f"{HAYSTACK_API}/metrics/context", timeout=5, headers=headers)
        res.raise_for_status()
        return res.json()

    return retry_with_backoff(_call, what="metrics fetch")


def _build_user_prompt(metrics, history):
    compact_history = [
        {"action": e["guarded_action"], "confidence": e["confidence"], "executed": e["executed"]}
        for e in history
    ]
    return (
        f"Current metrics (JSON): {json.dumps(metrics)}\n"
        f"Recent decisions oldest->newest (JSON): "
        f"{json.dumps(compact_history) if compact_history else '[]'}\n"
        "Return the JSON decision object now."
    )


def _llm_raw(metrics, history):
    """Single structured-output LLM call. Returns the raw response text."""
    user_prompt = _build_user_prompt(metrics, history)

    if AI_PROVIDER == "gemini":
        resp = _gemini_model.generate_content(
            f"{SYSTEM_GUIDANCE}\n\n{user_prompt}",
            generation_config={"response_mime_type": "application/json"},
        )
        return resp.text

    completion = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_GUIDANCE},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
    )
    return completion.choices[0].message.content


def _extract_json(text):
    """Parse a JSON object out of an LLM response, tolerating code fences."""
    if not text or not text.strip():
        raise ValueError("empty LLM response")
    text = text.strip()
    if text.startswith("```"):
        inner = text.split("```")
        text = inner[1] if len(inner) > 1 else text
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
        text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            return json.loads(text[start : end + 1])
        raise


def _no_action(downgrade, *, confidence=0.0, reasoning="", raw_action=None):
    return {
        "action": "ok",
        "confidence": confidence,
        "reasoning": reasoning,
        "raw_action": raw_action,
        "downgrade": downgrade,
    }


def get_llm_decision(metrics, history):
    """Return a guarded decision dict.

    Keys: ``action`` (safe to feed into hysteresis -- forced to "ok" on any
    failure), ``confidence``, ``reasoning``, ``raw_action`` (what the model
    actually said, or None), and ``downgrade`` naming which guard fired:
    ``llm_error`` | ``schema_failure`` | ``out_of_enum`` | ``low_confidence`` |
    ``None``.
    """
    try:
        raw_text = retry_with_backoff(lambda: _llm_raw(metrics, history), what="LLM call")
    except Exception as exc:  # rate limit, timeout, connection, API error, ...
        logger.warning(
            "[llm_error] LLM call failed after %d attempts; " "no action taken: %s",
            MAX_RETRIES,
            exc,
        )
        return _no_action("llm_error")

    try:
        parsed = _extract_json(raw_text)
    except ValueError as exc:  # includes json.JSONDecodeError
        logger.warning(
            "[schema_failure] LLM response was not valid JSON; " "no action taken: %s | raw=%r",
            exc,
            raw_text,
        )
        return _no_action("schema_failure")

    try:
        jsonschema_validate(parsed, DECISION_SCHEMA)
    except ValidationError as exc:
        if exc.validator == "enum" and list(exc.absolute_path) == ["action"]:
            logger.warning(
                "[out_of_enum] LLM returned action=%r which is not " "one of %s; no action taken",
                parsed.get("action"),
                VALID_ACTIONS,
            )
            return _no_action("out_of_enum", raw_action=parsed.get("action"))
        logger.warning(
            "[schema_failure] LLM response failed schema validation; "
            "no action taken: %s | raw=%r",
            exc.message,
            raw_text,
        )
        return _no_action("schema_failure")

    raw_action = parsed["action"]
    confidence = float(parsed["confidence"])
    reasoning = str(parsed.get("reasoning", ""))

    if raw_action != "ok" and confidence < MIN_CONFIDENCE:
        logger.warning(
            "[low_confidence] LLM recommended %r but confidence "
            "%.2f < %.2f threshold; no action taken",
            raw_action,
            confidence,
            MIN_CONFIDENCE,
        )
        return _no_action(
            "low_confidence", confidence=confidence, reasoning=reasoning, raw_action=raw_action
        )

    return {
        "action": raw_action,
        "confidence": confidence,
        "reasoning": reasoning,
        "raw_action": raw_action,
        "downgrade": None,
    }


def _guarded_actions(history):
    return [e["guarded_action"] for e in history]


def hysteresis_satisfied(history):
    """True when the newest guarded action is a non-"ok" action that has been
    recommended for the last ``CONFIRM_CYCLES`` consecutive cycles."""
    actions = _guarded_actions(history)
    if len(actions) < CONFIRM_CYCLES:
        return False
    recent = actions[-CONFIRM_CYCLES:]
    candidate = recent[-1]
    return candidate != "ok" and all(a == candidate for a in recent)


def _trailing_run(history):
    """How many consecutive most-recent cycles share the newest action."""
    actions = _guarded_actions(history)
    if not actions:
        return 0
    candidate, n = actions[-1], 0
    for a in reversed(actions):
        if a != candidate:
            break
        n += 1
    return n


def _format_slack(metrics, data_source, decision, executed, hold_reason, heartbeat):
    tag = "LIVE" if data_source == "live" else f"{str(data_source).upper()} DATA"
    if executed:
        headline = f":rotating_light: EXECUTED {decision['action']}"
    elif hold_reason:
        headline = f"holding {decision['action']} — {hold_reason}"
    else:
        headline = f"action: {decision['action']}"
    prefix = "[heartbeat] " if heartbeat and not executed else ""
    dg = f" (downgraded: {decision['downgrade']})" if decision.get("downgrade") else ""
    return (
        f"{prefix}AI Agent [{tag}] {headline}{dg} | "
        f"confidence={decision['confidence']:.2f} | "
        f"reason={decision['reasoning'] or 'n/a'} | metrics={metrics}"
    )


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    logger.info(
        "Starting AI agent (provider=%s, model=%s, poll=%.0fs, "
        "confirm_cycles=%d, cooldown=%.0fs, min_confidence=%.2f)",
        AI_PROVIDER.upper(),
        ACTIVE_MODEL,
        POLL_INTERVAL_SECONDS,
        CONFIRM_CYCLES,
        SCALING_COOLDOWN_SECONDS,
        MIN_CONFIDENCE,
    )

    agent_metrics.start_metrics_server()

    decision_history = deque(maxlen=DECISION_HISTORY_SIZE)
    last_scaling_ts = 0.0
    last_notified_key = None  # (kind, ...) tuple; None forces first send
    last_heartbeat_ts = 0.0

    while True:
        cycle_start = time.time()
        try:
            metrics = get_metrics()
            data_source = metrics.get("data_source", "unknown")
            agent_metrics.set_data_source(data_source)

            decision = get_llm_decision(metrics, list(decision_history))
            guarded_action = decision["action"]
            agent_metrics.decisions_total.labels(action=guarded_action).inc()
            if decision["downgrade"]:
                agent_metrics.llm_downgrades_total.labels(reason=decision["downgrade"]).inc()

            decision_ref = "dec-" + uuid.uuid4().hex[:10]
            context = {
                "metrics": metrics,
                "reasoning": decision["reasoning"],
                "confidence": decision["confidence"],
                "data_source": data_source,
                "audit_ref": decision_ref,
            }

            entry = {
                "guarded_action": guarded_action,
                "raw_action": decision["raw_action"],
                "confidence": round(decision["confidence"], 2),
                "downgrade": decision["downgrade"],
                "ref": decision_ref,
                "executed": False,
            }
            decision_history.append(entry)

            executed = False
            hold_reason = None
            now = time.time()

            if hysteresis_satisfied(decision_history):
                if now - last_scaling_ts < SCALING_COOLDOWN_SECONDS:
                    remaining = SCALING_COOLDOWN_SECONDS - (now - last_scaling_ts)
                    hold_reason = f"cooldown, {remaining:.0f}s left"
                    logger.info("Holding %s: %s", guarded_action, hold_reason)
                else:
                    logger.info(
                        "Requesting %s (confidence=%.2f): %s",
                        guarded_action,
                        decision["confidence"],
                        decision["reasoning"] or "n/a",
                    )
                    result = execute_action(guarded_action, context=context)
                    outcome = getattr(result, "outcome", "executed")
                    entry["outcome"] = outcome
                    agent_metrics.actions_total.labels(outcome=outcome).inc()
                    # Start the cooldown on any handled outcome so the agent
                    # does not re-fire (or re-queue an approval / PR) every cycle.
                    last_scaling_ts = now
                    if outcome == "executed":
                        executed = True
                        entry["executed"] = True
                    elif outcome in ("pr_opened", "pr_updated"):
                        pr_url = getattr(result, "pr_url", None)
                        entry["pr_url"] = pr_url
                        hold_reason = f"GitOps PR {outcome.split('_')[1]}: {pr_url}"
                        logger.info("Proposed %s via GitOps PR: %s", guarded_action, pr_url)
                    elif outcome != "dry_run":
                        hold_reason = f"executor: {outcome}"
                        if getattr(result, "approval_id", None):
                            hold_reason += f" ({result.approval_id})"
                        logger.info("Holding %s: %s", guarded_action, hold_reason)
            elif guarded_action != "ok":
                hold_reason = (
                    f"awaiting confirmation " f"{_trailing_run(decision_history)}/{CONFIRM_CYCLES}"
                )
                logger.info("Holding %s: %s", guarded_action, hold_reason)
            else:
                logger.info(
                    "No action (confidence=%.2f, downgrade=%s)",
                    decision["confidence"],
                    decision["downgrade"],
                )

            # ---- notification gating: only on change or heartbeat ----
            notify_key = ("status", guarded_action, data_source, executed)
            heartbeat_due = (now - last_heartbeat_ts) >= SLACK_HEARTBEAT_SECONDS
            if executed or notify_key != last_notified_key or heartbeat_due:
                notify(
                    _format_slack(
                        metrics, data_source, decision, executed, hold_reason, heartbeat_due
                    )
                )
                last_notified_key = notify_key
                last_heartbeat_ts = now

        except Exception as exc:
            logger.exception("Error in main loop")
            agent_metrics.errors_total.inc()
            now = time.time()
            err_key = ("error", type(exc).__name__)
            heartbeat_due = (now - last_heartbeat_ts) >= SLACK_HEARTBEAT_SECONDS
            if err_key != last_notified_key or heartbeat_due:
                notify(
                    f"AI Agent Error: {type(exc).__name__}: {exc}", subject="AI DevOps Agent ERROR"
                )
                last_notified_key = err_key
                last_heartbeat_ts = now

        finally:
            agent_metrics.cycles_total.inc()
            try:
                agent_metrics.approval_queue_depth.set(audit.pending_approval_count())
            except Exception:  # observability must never break the loop
                logger.debug("could not read approval queue depth", exc_info=True)

        elapsed = time.time() - cycle_start
        time.sleep(max(POLL_INTERVAL_SECONDS - elapsed, 0.0))


if __name__ == "__main__":
    main()
