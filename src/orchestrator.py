import logging
from prompts import (
    SUMMARY_SYSTEM_PROMPT, RISK_GAP_SYSTEM_PROMPT, FOLLOWUP_SYSTEM_PROMPT,
    SIZING_AGENT_SYSTEM_PROMPT, FOUR_FACTOR_ASSESSMENT_SYSTEM_PROMPT,
    CHUNK_SUMMARY_PROMPT,
    build_summary_input, build_risk_gap_input, build_followup_input,
    build_sizing_input, build_four_factor_input,
    get_missing_fields,
)
from llm_client import call_llm, submit_to_backend
from doc_extractor import is_too_long, chunk_text
 
log = logging.getLogger("intake.orchestrator")
 
 
# ── Document preparation (unchanged) ──
 
def prepare_doc_text(doc_text, config):
    if not doc_text or not is_too_long(doc_text):
        log.info(f"[DOC] Text fits in context ({len(doc_text or '')} chars)")
        return doc_text
 
    log.info(f"[DOC] Text too long ({len(doc_text)} chars) — chunking and summarising")
 
    chunks = chunk_text(doc_text)
    summaries = []
 
    for i, chunk in enumerate(chunks):
        log.info(f"[DOC] Summarising chunk {i + 1}/{len(chunks)} ({len(chunk)} chars)")
        try:
            result = call_llm(CHUNK_SUMMARY_PROMPT, chunk, config)
            if isinstance(result, dict):
                summary = result.get("summary", str(result))
            else:
                summary = str(result)
            summaries.append(summary)
        except Exception as e:
            log.warning(f"[DOC] Chunk {i + 1} summarisation failed: {e}")
            summaries.append(chunk[:5000])
 
    combined = "\n\n---\n\n".join(summaries)
    log.info(f"[DOC] Combined summary: {len(combined)} chars (from {len(doc_text)} original)")
    return combined
 
 
# ── Sizing Agent ──
 
def run_sizing(summary, config):
    log.info("[SIZING] Running Sizing Agent")
    try:
        result = call_llm(SIZING_AGENT_SYSTEM_PROMPT,
                          build_sizing_input(summary), config)
        log.info(f"[SIZING] size={result.get('request_size')} "
                 f"total={result.get('total_score')} "
                 f"scope={result.get('scope_of_change', {}).get('score')} "
                 f"effort={result.get('delivery_effort', {}).get('score')} "
                 f"systems={result.get('system_dependency_count', {}).get('score')} "
                 f"governance={result.get('governance', {}).get('score')}")
        return result
    except Exception as e:
        log.error(f"[SIZING] Failed: {e}", exc_info=True)
        return {
            "scope_of_change":        {"score": 2, "reasoning": "Unable to assess"},
            "delivery_effort":        {"score": 2, "reasoning": "Unable to assess"},
            "system_dependency_count": {"score": 2, "reasoning": "Unable to assess"},
            "governance":             {"score": 1, "reasoning": "Unable to assess"},
            "total_score": 7,
            "request_size": "Medium",
        }
    

# ── Four-Factor Assessment Agent ──
def run_four_factor(summary, config):
    log.info("[FOUR_FACTOR] Running Four-Factor Assessment")

    try:
        result = call_llm(
            FOUR_FACTOR_ASSESSMENT_SYSTEM_PROMPT,
            build_four_factor_input(summary),
            config,
        )

        log.info(
            f"[FOUR_FACTOR] "
            f"BC={result.get('business_criticality', {}).get('level')} "
            f"COMP={result.get('complexity', {}).get('level')} "
            f"FEAS={result.get('feasibility', {}).get('level')} "
            f"READ={result.get('business_readiness', {}).get('level')} "
            f"TIER={result.get('overall_viability', {}).get('tier')} "
            f"SCORE={result.get('overall_viability', {}).get('score')}"
        )

        return result

    except Exception as e:
        log.error(f"[FOUR_FACTOR] Failed: {e}", exc_info=True)

        return {
            "business_criticality": {"level": "Low", "reasoning": "Unable to assess"},
            "complexity": {"level": "Moderate", "reasoning": "Unable to assess"},
            "feasibility": {"level": "Moderate", "reasoning": "Unable to assess"},
            "business_readiness": {"level": "Not Ready", "reasoning": "Unable to assess"},
            "overall_viability": {
                "tier": "Requires Scoring",
                "score": 0,
                "summary": "Assessment could not be completed"
            },
            "risk_flags": ["Assessment failed"],
            "improvement_opportunities": []
        }

 
 
# ── Follow-up (accepts sizing) ──
 
def run_followup(phase, config, summary=None, risk_gap=None,
                  round_number=1, intake_mode=None,
                  missing_fields=None, user_response="",
                  requester_name="", sizing=None, four_factor=None):
    log.info(f"[FOLLOWUP] phase={phase} mode={intake_mode} "
             f"missing={len(missing_fields or [])} user='{user_response[:60]}' "
             f"requester={requester_name}")
 
    result = call_llm(
        FOLLOWUP_SYSTEM_PROMPT,
        build_followup_input(phase, summary, risk_gap, round_number,
                              intake_mode, missing_fields, user_response,
                              requester_name, sizing_dict=sizing, four_factor_dict=four_factor),
        config,
    )
 
    mode           = result.get("mode")
    message        = result.get("message", "").strip()
    confirmed      = result.get("confirmed", False)
    field_updates  = result.get("field_updates", {})
 
    log.info(f"[FOLLOWUP] mode={mode} confirmed={confirmed} "
             f"field_updates={list(field_updates.keys())} message='{message[:60]}'")
 
    return {
        "message":        message,
        "mode":           mode,
        "confirmed":      confirmed,
        "field_updates":  field_updates,
    }
 
 
# ── Main turn pipeline (5-step) ──
 
def run_turn(user_text, doc_text, prior_answers, round_number,
              intake_mode, config, requester_name=""):
    log.info(f"[TURN {round_number}] -- Starting pipeline -- mode={intake_mode} "
             f"requester={requester_name}")
 
    prepared_doc = prepare_doc_text(doc_text, config)
 
    # Step 1: Summary extraction
    log.info(f"[TURN {round_number}] Step 1/5 — Summary LLM")
    summary = call_llm(
        SUMMARY_SYSTEM_PROMPT,
        build_summary_input(user_text, prepared_doc, prior_answers, requester_name),
        config,
    )
 
    if requester_name and not summary.get("requester_name"):
        summary["requester_name"] = requester_name
 
    missing = get_missing_fields(summary)
    filled = [k for k, v in summary.items() if v is not None and v != "" and v != []]
    log.info(f"[TURN {round_number}] Filled={filled}")
    log.info(f"[TURN {round_number}] Missing={missing}")
 
    # Step 2: Risk & Gap analysis
    log.info(f"[TURN {round_number}] Step 2/5 — Risk & Gap LLM")
    risk_gap = call_llm(RISK_GAP_SYSTEM_PROMPT, build_risk_gap_input(summary), config)
    log.info(f"[TURN {round_number}] Risks={len(risk_gap.get('risk_flags', []))} "
             f"Gaps={len(risk_gap.get('information_gaps', []))} "
             f"Conflicts={len(risk_gap.get('conflicts', []))} "
             f"Improvements={len(risk_gap.get('score_improvement_opportunities', []))}")
 
    # Step 3: Sizing Agent
    log.info(f"[TURN {round_number}] Step 3/5 — Sizing Agent")
    sizing = run_sizing(summary, config)
    
    # Step 4: Four-Factor Assessment Agent
    log.info(f"[TURN {round_number}] Step 4/5 — Four-Factor Assessment Agent")
    four_factor = run_four_factor(summary, config)

    # Step 5: Follow-up question (gathering phase)
    log.info(f"[TURN {round_number}] Step 5/5 — Follow-up LLM (missing={missing})")
    followup = run_followup("gathering", config, summary, risk_gap,
                             round_number, intake_mode, missing, "", requester_name,
                             sizing=sizing, four_factor=four_factor)
 
    if not followup["message"] and missing:
        log.info(f"[TURN {round_number}] No message but {len(missing)} missing — retrying")
        followup = run_followup("gathering", config, summary, risk_gap,
                                 round_number, intake_mode, missing, "", requester_name,
                                 sizing=sizing, four_factor=four_factor)
 
    is_complete = (len(missing) == 0)
    log.info(f"[TURN {round_number}] -- Pipeline done -- complete={is_complete}")
 
    return {
        "summary":     summary,
        "risk_gap":    risk_gap,
        "sizing":      sizing,
        "four_factor": four_factor,
        "message":     followup["message"],
        "is_complete": is_complete,
    }
 
 
# ── Field edits (unchanged) ──
 
def apply_field_updates(summary, field_updates):
    if not field_updates:
        log.info("[EDIT] No field_updates to apply")
        return summary
 
    updated = dict(summary)
    for key, value in field_updates.items():
        old_value = updated.get(key)
        updated[key] = value
        log.info(f"[EDIT] {key}: {old_value} -> {value}")
    return updated
 
 
# ── Refresh functions ──
 
def refresh_risk_gap(summary, config):
    log.info("[EDIT] Refreshing Risk & Gap analysis")
    return call_llm(RISK_GAP_SYSTEM_PROMPT, build_risk_gap_input(summary), config)
 
 
def refresh_sizing(summary, config):
    log.info("[EDIT] Refreshing Sizing assessment")
    return run_sizing(summary, config)

def refresh_four_factor(summary, config):
    log.info("[EDIT] Refreshing Four-Factor assessment")
    return run_four_factor(summary, config)
 
 
# ── Submit (includes sizing in payload) ──
 
def submit_request(summary, user_id, intake_mode, config, sizing=None, four_factor=None):
    log.info(f"[SUBMIT] Submitting for user={user_id} mode={intake_mode}")
    try:
        payload = dict(summary)
        if sizing:
            payload["_sizing"] = sizing
        if four_factor:
            payload["_four_factor"] = four_factor
        result = submit_to_backend(payload, user_id, intake_mode, config)
        log.info(f"[SUBMIT] Backend returned request_size={result.get('request_size')}")
        return result
    except Exception as e:
        log.error(f"[SUBMIT] Failed: {e}")
        return {"error": str(e)}
 
 
def merge_answers(prior_answers, new_answers):
    merged = dict(prior_answers)
    for key, value in new_answers.items():
        if isinstance(value, list):
            existing = merged.get(key, []) or []
            if not isinstance(existing, list):
                existing = [existing]
            combined = existing + value
            seen = set()
            deduped = []
            for item in combined:
                if item not in seen:
                    seen.add(item)
                    deduped.append(item)
            merged[key] = deduped
        else:
            if value:
                merged[key] = value
    return merged