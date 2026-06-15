import asyncio
import logging
 
from azure.identity import ManagedIdentityCredential
from microsoft_teams.api import MessageActivity, TypingActivityInput
from microsoft_teams.apps import ActivityContext, App
 
from config import Config
from llm_config import load_config
from orchestrator import (run_followup, run_turn, apply_field_updates,
                           refresh_risk_gap, refresh_sizing, refresh_four_factor,
                           submit_request, merge_answers)
from doc_extractor import extract_text
from blob_service import BlobUploader, download_file
 
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
log = logging.getLogger("intake.app")
 
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("azure.identity").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
 
config = Config()
llm_cfg = load_config()
sessions = {}
blob_uploader = BlobUploader()
 
ERR_GENERAL = ("Something went wrong while processing your request. "
               "Please try again or type **restart** to start over.")
ERR_LLM     = ("I'm having trouble connecting to the AI service right now. "
               "Please try again in a moment.")
ERR_FILE    = "File upload failed: {}"
ERR_SUBMIT  = ("Your summary was confirmed but there was an issue "
               "submitting to the backend. The team has been notified.")
 
 
def get_session(conv_id, requester_name="", user_id="unknown"):
    if conv_id not in sessions:
        log.info(f"[SESSION] New session: {conv_id[:20]}... requester={requester_name}")
        sessions[conv_id] = {
            "phase":           "mode_selection",
            "intake_mode":     None,
            "user_text":       "",
            "doc_text":        "",
            "doc_files":       [],
            "prior_answers":   {},
            "round_number":    0,
            "summary":         {},
            "risk_gap":        {},
            "four_factor":     {},          # NEW
            "sizing":          {},          # NEW
            "requester_name":  requester_name,
            "user_id":         user_id,
        }
    return sessions[conv_id]
 
 
async def send_typing_until_done(ctx, event):
    while not event.is_set():
        try:
            await ctx.reply(TypingActivityInput())
        except Exception:
            pass
        await asyncio.sleep(2)
 
 
def create_token_factory():
    if config.APP_TYPE == "UserAssignedMsi":
        def get_token(scopes, tenant_id=None):
            credential = ManagedIdentityCredential(client_id=config.APP_ID)
            scopes_list = [scopes] if isinstance(scopes, str) else scopes
            token = credential.get_token(*scopes_list)
            return token.token
        return get_token
    return None
 
 
app = App(token=create_token_factory())
 
 
async def handle_file_upload(ctx, session, attachment):
    file_name = attachment.name
    download_url = attachment.content.get("downloadUrl")
    log.info(f"[FILE] Processing: {file_name}")
 
    file_bytes = await asyncio.to_thread(download_file, download_url)
    blob_url = await asyncio.to_thread(blob_uploader.upload, file_name, file_bytes)
    doc_text = await asyncio.to_thread(extract_text, file_name, file_bytes)
 
    log.info(f"[FILE] Blob: {blob_url} | Text: {len(doc_text)} chars")
 
    labelled = f"\n\n=== DOCUMENT: {file_name} ===\n{doc_text}\n=== END: {file_name} ==="
    session["doc_text"] = (session["doc_text"] + labelled).strip()
    session["doc_files"].append(file_name)
 
    return file_name, blob_url, doc_text
 
 
# ── Helper: refresh assessments after a field edit ──
 
async def _refresh_assessments(session, llm_cfg):
    """Re-run risk_gap and sizing after summary edits."""
    session["risk_gap"] = await asyncio.to_thread(
        refresh_risk_gap, session["summary"], llm_cfg,
    )
    session["sizing"] = await asyncio.to_thread(
        refresh_sizing, session["summary"], llm_cfg,
    )
    session["four_factor"] = await asyncio.to_thread(
        refresh_four_factor, session["summary"], llm_cfg,
    )
 
 
# ── Helper: common kwargs for confirming-phase run_followup ──
 
def _confirming_followup_args(session, llm_cfg, **kwargs):
    base = dict(
        phase="confirming",
        config=llm_cfg,
        summary=session["summary"],
        risk_gap=session["risk_gap"],
        intake_mode=session["intake_mode"],
        requester_name=session["requester_name"],
        sizing=session["sizing"],
        four_factor=session["four_factor"],
    )
    base.update(kwargs)
    return base
 
 
@app.on_message
async def handle_message(ctx: ActivityContext[MessageActivity]):
    typing_done = asyncio.Event()
    typing_task = asyncio.create_task(send_typing_until_done(ctx, typing_done))
 
    try:
        text    = (ctx.activity.text or "").strip()
        conv_id = ctx.activity.conversation.id
        user_id = ctx.activity.from_.id if ctx.activity.from_ else "unknown"
        requester_name = ctx.activity.from_.name if ctx.activity.from_ else ""
 
        session = get_session(conv_id, requester_name, user_id)
        rname   = session["requester_name"]
 
        # ── Restart ──
        if text.lower() in ("restart", "reset", "start over"):
            if conv_id in sessions:
                del sessions[conv_id]
            session = get_session(conv_id, requester_name, user_id)
            try:
                result = await asyncio.to_thread(
                    run_followup, "mode_selection", llm_cfg,
                    user_response="", requester_name=rname,
                )
                await ctx.send(result["message"])
            except Exception as e:
                log.error(f"[RESTART] Error: {e}", exc_info=True)
                await ctx.send(ERR_LLM)
            return
 
        # ── File attachments ──
        has_file = False
        uploaded_names = []
        if ctx.activity.attachments:
            for att in ctx.activity.attachments:
                if att.content_type == "application/vnd.microsoft.teams.file.download.info":
                    try:
                        file_name, blob_url, doc_text = await handle_file_upload(
                            ctx, session, att
                        )
                        has_file = True
                        uploaded_names.append(file_name)
                    except Exception as e:
                        log.error(f"[FILE] Failed: {e}", exc_info=True)
                        await ctx.send(f"⚠️ **{att.name}** failed: {e}")
                        continue
 
            if uploaded_names:
                names = ", ".join(f"**{n}**" for n in uploaded_names)
                total = len(session["doc_files"])
                await ctx.send(f"✅ {names} uploaded and processed. "
                               f"({total} document{'s' if total > 1 else ''} total)")
 
        if has_file and session["phase"] == "mode_selection":
            if not text:
                await ctx.send("Got it! Now please choose your intake mode to continue.")
                return
 
        if has_file and session["phase"] == "gathering" and not text:
            text = f"[Documents uploaded: {', '.join(uploaded_names)}]"
 
        log.info(f"[MSG] phase={session['phase']} mode={session['intake_mode']} "
                 f"round={session['round_number']} requester={rname} "
                 f"has_file={has_file} text='{text[:80]}'")
 
        # ── Phase 0: Mode Selection ──
        if session["phase"] == "mode_selection":
            log.info("[PHASE] Mode Selection")
            try:
                result = await asyncio.to_thread(
                    run_followup, "mode_selection", llm_cfg,
                    user_response=text, requester_name=rname,
                )
            except Exception as e:
                log.error(f"[PHASE 0] LLM error: {e}", exc_info=True)
                await ctx.send(ERR_LLM)
                return
 
            if result["mode"]:
                session["intake_mode"] = result["mode"]
                session["phase"] = "gathering"
                log.info(f"[PHASE] Mode: {result['mode']} -> Gathering")
 
                if session["doc_text"]:
                    await ctx.send(result["message"])
                    try:
                        session["round_number"] = 1
                        turn = await asyncio.to_thread(
                            run_turn, session["user_text"], session["doc_text"],
                            session["prior_answers"], session["round_number"],
                            session["intake_mode"], llm_cfg, rname,
                        )
                    except Exception as e:
                        log.error(f"[PHASE 0->1] Pipeline error: {e}", exc_info=True)
                        await ctx.send(ERR_LLM)
                        return
 
                    if turn["is_complete"]:
                        session["phase"]   = "confirming"
                        session["summary"] = turn["summary"]
                        session["risk_gap"] = turn["risk_gap"]
                        session["sizing"]  = turn["sizing"]
                        session["four_factor"] = turn.get("four_factor", {})  # NEW
                        try:
                            followup = await asyncio.to_thread(
                                run_followup,
                                **_confirming_followup_args(session, llm_cfg),
                            )
                            await ctx.send(followup["message"])
                        except Exception as e:
                            log.error(f"[PHASE 0->2] Error: {e}", exc_info=True)
                            await ctx.send(ERR_LLM)
                    else:
                        await ctx.send(turn["message"])
                    return
 
            await ctx.send(result["message"])
 
        # ── Phase 1: Gathering ──
        elif session["phase"] == "gathering":
            log.info("[PHASE] Gathering")
            if text:
                session["round_number"] += 1
                session["prior_answers"][f"round{session['round_number']}"] = text
                session["user_text"] = (session["user_text"] + "\n" + text).strip()
 
            try:
                result = await asyncio.to_thread(
                    run_turn, session["user_text"], session["doc_text"],
                    session["prior_answers"], session["round_number"],
                    session["intake_mode"], llm_cfg, rname,
                )
            except Exception as e:
                log.error(f"[PHASE 1] Pipeline error: {e}", exc_info=True)
                await ctx.send(ERR_LLM)
                return
 
            if result["is_complete"]:
                log.info("[PHASE] Gathering complete -> Confirming")
                session["phase"]   = "confirming"
                session["summary"] = result["summary"]
                session["risk_gap"] = result["risk_gap"]
                session["sizing"]  = result["sizing"]
                session["four_factor"] = result.get("four_factor", {})  # NEW
                try:
                    followup = await asyncio.to_thread(
                        run_followup,
                        **_confirming_followup_args(session, llm_cfg),
                    )
                    await ctx.send(followup["message"])
                except Exception as e:
                    log.error(f"[PHASE 1->2] Error: {e}", exc_info=True)
                    await ctx.send(ERR_LLM)
            else:
                await ctx.send(result["message"])
 
        # ── Phase 2: Confirming ──
        elif session["phase"] == "confirming":
            log.info("[PHASE] Confirming")
            try:
                followup = await asyncio.to_thread(
                    run_followup,
                    **_confirming_followup_args(session, llm_cfg,
                                                user_response=text),
                )
            except Exception as e:
                log.error(f"[PHASE 2] LLM error: {e}", exc_info=True)
                await ctx.send(ERR_LLM)
                return
 
            if followup["confirmed"]:
                log.info("[PHASE] Confirmed! Submitting...")
                await ctx.send(followup["message"])
                try:
                    backend_result = await asyncio.to_thread(
                        submit_request, session["summary"],
                        session["user_id"], session["intake_mode"], llm_cfg,
                        sizing=session["sizing"],
                        four_factor=session["four_factor"],
                    )
                except Exception as e:
                    log.error(f"[SUBMIT] Error: {e}", exc_info=True)
                    await ctx.send(ERR_SUBMIT)
                    del sessions[conv_id]
                    return
 
                if "error" in backend_result:
                    await ctx.send(ERR_SUBMIT)
                else:
                    request_size = backend_result.get("request_size", "Unknown")
                    if request_size == "Small":
                        await ctx.send(
                            "Your request has been classified as **Small** — "
                            "it will be handled directly by your IT Business Partner. "
                            "No EVS intake ticket is required."
                        )
                    else:
                        evs_key = backend_result.get("jira_key", "")
                        msg = (f"Your request has been classified as **{request_size}** "
                               f"and submitted to EVS for triage.")
                        if evs_key:
                            msg += f" Jira ticket: **{evs_key}**"
                        await ctx.send(msg)
                del sessions[conv_id]
 
            else:
                if followup.get("field_updates"):
                    log.info(f"[PHASE] Applying: {list(followup['field_updates'].keys())}")
                    session["summary"] = apply_field_updates(
                        session["summary"], followup["field_updates"]
                    )
                    try:
                        await _refresh_assessments(session, llm_cfg)
                    except Exception as e:
                        log.error(f"[PHASE 2] Assessment refresh error: {e}", exc_info=True)
                        await ctx.send(ERR_LLM)
                        return
 
                    await ctx.send(followup["message"])
 
                    try:
                        confirm = await asyncio.to_thread(
                            run_followup,
                            **_confirming_followup_args(session, llm_cfg,
                                                        user_response="show full summary"),
                        )
                        await ctx.send(confirm["message"])
                    except Exception as e:
                        log.error(f"[PHASE 2] Summary error: {e}", exc_info=True)
                        await ctx.send(ERR_LLM)
                else:
                    log.info("[PHASE] Asking for clarification")
                    session["phase"] = "editing"
                    await ctx.send(followup["message"])
 
        # ── Phase 3: Editing ──
        elif session["phase"] == "editing":
            log.info("[PHASE] Editing")
            try:
                followup = await asyncio.to_thread(
                    run_followup,
                    **_confirming_followup_args(session, llm_cfg,
                                                user_response=text),
                )
            except Exception as e:
                log.error(f"[PHASE 3] LLM error: {e}", exc_info=True)
                await ctx.send(ERR_LLM)
                return
 
            if followup.get("field_updates"):
                log.info(f"[PHASE] Applying: {list(followup['field_updates'].keys())}")
                session["summary"] = apply_field_updates(
                    session["summary"], followup["field_updates"]
                )
                try:
                    await _refresh_assessments(session, llm_cfg)
                except Exception as e:
                    log.error(f"[PHASE 3] Assessment refresh error: {e}", exc_info=True)
                    await ctx.send(ERR_LLM)
                    return
 
                session["phase"] = "confirming"
                await ctx.send(followup["message"])
 
                try:
                    confirm = await asyncio.to_thread(
                        run_followup,
                        **_confirming_followup_args(session, llm_cfg,
                                                    user_response="show full summary"),
                    )
                    await ctx.send(confirm["message"])
                except Exception as e:
                    log.error(f"[PHASE 3] Summary error: {e}", exc_info=True)
                    await ctx.send(ERR_LLM)
            else:
                await ctx.send(followup["message"])
 
    except Exception as e:
        log.error(f"[FATAL] Unhandled error: {e}", exc_info=True)
        try:
            await ctx.send(ERR_GENERAL)
        except Exception:
            log.error("[FATAL] Could not send error message")
 
    finally:
        typing_done.set()
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass
 
 
if __name__ == "__main__":
    log.info("[START] Corp IT Intake Agent starting...")
    asyncio.run(app.start())