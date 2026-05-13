"""Analysis prompts, attribute schemas, and column definitions.

Columns split into two groups:
  * CSV_COLS — sourced directly from the uploaded CDR/CSV (Onextel format).
  * AI_COLS  — produced by the transcription + analysis pipeline.

Both groups combine into META_COLS, which drives the Redshift INSERT.
Per-call-type ATTRIBUTE columns (28 inbound / 30 outbound) live alongside.
"""

# ─── Attribute keys (AI-produced, per call type) ─────────────────

INBOUND_ATTRS = [
    "repeat_call_flag", "primary_intent",
    "call_preventable", "secondary_hidden_intent", "intent_recognized_correctly", "complaint_type",
    "complaint_severity", "fcr", "resolution_promised", "unresolved_intent_at_end",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "expressed_satisfaction",
    "agent_mentioned_generic", "customer_reaction_generic", "reason_resistance_generic",
    "generic_switch_completed", "upsell_crosssell_opportunity", "upsell_crosssell_attempt",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "agent_handled_objection", "negative_agent_behavior_flags",
]

OUTBOUND_ATTRS = [
    "primary_call_objective", "call_objective_achieved", "reason_for_non_achievement",
    "customer_action_committed", "follow_up_required", "follow_up_to_inbound_complaint",
    "customer_receptivity_at_opening", "opt_out_expressed", "dissatisfaction_with_contact",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "expressed_satisfaction",
    "agent_mentioned_generic", "substitution_pitch_quality", "customer_reaction_generic",
    "reason_resistance_generic", "generic_switch_completed", "upsell_crosssell_opportunity",
    "upsell_crosssell_attempt", "customer_referenced_digital", "competitor_mentioned",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "agent_handled_objection", "negative_agent_behavior_flags",
]


def attrs_for(call_type: str) -> list[str]:
    return OUTBOUND_ATTRS if (call_type or "").lower() == "outbound" else INBOUND_ATTRS


# ─── AI-produced non-attribute fields ────────────────────────────

EXTRACTED_FIELDS = [
    "agent_name_ai",            # model-extracted agent name (cross-check against CSV)
    "brand_mentioned",          # brand/company name heard in the call
    "key_customer_quote",       # most business-relevant customer line, verbatim
    "key_agent_quote",          # most business-relevant agent line, verbatim
    "business_observation",     # one-sentence actionable interpretation
]

# Story is a flexible SUPER/JSON column — shape may vary per call.
STORY_FIELD = "story"


# ─── CSV columns (Onextel CDR export) ────────────────────────────
# Keys = Redshift column names (snake_case). Values = CSV header from sample
# export. csv_ingest normalises headers to these keys.

CSV_COLS = [
    "call_uuid",                 # unique, used for idempotency
    "date_time",                 # call start timestamp
    "customer_name",
    "customer_number",
    "contact_unique_id",
    "did_clid",                  # company inbound number
    "created_on",
    "campaign_name",
    "queue_name",
    "list_name",
    "call_direction",            # "INBOUND" / "OUTBOUND" from CSV
    "call_status",               # e.g. "Connected Call", "Missed Call"
    "agent_name",                # CSV authoritative
    "agent_email",
    "agent_username",
    "agent_number",
    "abandoned_on_agents",
    "customer_call_setup_time",
    "duration",                  # HH:MM:SS string
    "total_call_duration",       # HH:MM:SS string
    "ivr_duration",
    "wrapup_time",
    "total_hold_time",
    "hold_time_detail",
    "total_mute_time",
    "mute_time_detail",
    "agent_ringing_time",
    "hangup_cause",
    "hangup_cause_code",
    "call_type",                 # "inbound" / "outbound" (primary pipeline switch)
    "disposition",
    "sub_disposition",
    "call_back_disposition",
    "custom_field_data",
    "remark",
    "recording_url",             # URL to the MP3
    "disconnected_by",
    "crm_tickets",
    "queue_wait_time",
    "pulse",
    "dtmfs",
    "media_ip",
    "media_port",
]

# Map CSV header (as exported) → normalised snake_case column.
CSV_HEADER_TO_COL = {
    "Date Time": "date_time",
    "Call uuid": "call_uuid",
    "Customer Name": "customer_name",
    "Customer Number": "customer_number",
    "Contact unique id": "contact_unique_id",
    "DID/CLID": "did_clid",
    "Created On": "created_on",
    "Campaign Name": "campaign_name",
    "Queue name": "queue_name",
    "List Name": "list_name",
    "Call Direction": "call_direction",
    "Call Status": "call_status",
    "Agent Name": "agent_name",
    "Agent Email": "agent_email",
    "Agent Username": "agent_username",
    "Agent Number": "agent_number",
    "Abandoned on Agents": "abandoned_on_agents",
    "Customer Call Setup Time": "customer_call_setup_time",
    "Duration": "duration",
    "Total Call Duration": "total_call_duration",
    "IVR Duration": "ivr_duration",
    "Wrapup Time": "wrapup_time",
    "Total Hold Time": "total_hold_time",
    "Hold Time Detail": "hold_time_detail",
    "Total Mute Time": "total_mute_time",
    "Mute Time Detail": "mute_time_detail",
    "Agent Ringing Time": "agent_ringing_time",
    "Hangup Cause": "hangup_cause",
    "Hangup Cause Code": "hangup_cause_code",
    "Call Type": "call_type",
    "Disposition": "disposition",
    "Sub Disposition": "sub_disposition",
    "Call Back Disposition": "call_back_disposition",
    "Custom Field Data": "custom_field_data",
    "Remark": "remark",
    "Recording": "recording_url",
    "Disconnected By": "disconnected_by",
    "CRM Tickets": "crm_tickets",
    "Queue Wait Time": "queue_wait_time",
    "Pulse": "pulse",
    "DTMFs": "dtmfs",
    "Media IP": "media_ip",
    "Media Port": "media_port",
}

# AI-produced fields that accompany every row (in addition to CSV cols).
AI_COLS = [
    "transcription_mode",   # 'combined' | 'assemblyai'
    "model_used",           # e.g. 'google/gemini-2.5-flash' or 'assemblyai:universal-2 + anthropic/claude-sonnet-4.5'
    "agent_name_ai",
    "brand_mentioned",
    "key_customer_quote",
    "key_agent_quote",
    "business_observation",
    "summary",
    "transcript",
    "story",                # SUPER column (flexible JSON)
    "word_count",
    "processing_error",     # nullable — populated on failure rows
]

# Full column list fed to INSERT (excluding the per-call-type attribute columns).
META_COLS = CSV_COLS + AI_COLS


# ─── Analysis prompts (transcript-in) ────────────────────────────

_SHARED_OUTPUT_CONTRACT = """
OUTPUT FORMAT
Return ONLY a valid JSON object (no markdown fences, no commentary) with exactly FOUR keys:

1. "summary"    : A 2-3 sentence factual overview.

2. "extracted"  : Object with EXACTLY these 5 string keys ("Unknown" if no evidence):
   - agent_name_ai         : agent's name as heard in the call. "Unknown" if not stated.
   - brand_mentioned       : company/brand heard, e.g. "Zeno Health". "Unknown" if not stated.
   - key_customer_quote    : single most business-relevant verbatim CUSTOMER line, ORIGINAL language, ≤400 chars.
   - key_agent_quote       : single most business-relevant verbatim AGENT line, ORIGINAL language, ≤400 chars.
   - business_observation  : ONE short sentence (≤500 chars) of actionable interpretation — retention risk, upsell opening, root-cause hint, next-best-action. Do NOT repeat the summary.

3. "story"      : Object (FLEXIBLE SHAPE — shape what fits this specific call). Recommended skeleton:
   {
     "headline"           : short 1-line hook that would make someone want to read,
     "genre"              : short slug, e.g. "churn_risk", "product_inquiry", "upsell_failure", "complaint_resolution",
     "prose"              : 1-2 paragraph narrative of the call (80-250 words) written as a case note — who called whom, what happened, where tension arose, how it ended. Weave in named entities.
     "acts"               : [ {"label": "opening|discovery|tension|resolution|closing", "beat": "one sentence"}, ... ],
     "characters"         : {"agent": "...", "customer": "...", "brand": "..."},
     "key_quotes"         : [ {"speaker": "agent|customer", "text": "verbatim line"} ],
     "insights"           : [ "one-line insight", ... ],
     "recommended_action" : "one concrete next-best-action for the business"
   }
   You MAY add, remove, or rename keys if the call demands a different structure — e.g. an outbound pitch might add "objections" or "next_steps". The shape is deliberately flexible; prioritise clarity over schema rigidity.

4. "attributes" : Object with the per-call-type attribute keys listed below.

RULES: Output ONLY JSON. When uncertain use "Unknown" in strings. For "attributes" all values must be flat strings. "story" may contain nested objects and arrays. Quotes in "extracted" and "story.key_quotes" MUST appear verbatim in the transcript.
"""


INBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for inbound CRM calls at a healthcare/pharmacy company.
You will receive a transcript of an inbound call. Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one inbound CRM call (order, query, or complaint).
- Speaker labels (e.g. "Speaker A", "Speaker B") may be present. Infer who is the Agent and who is the Customer from conversational context.
- The transcript may contain Hindi, Hinglish (Hindi-English mix), or regional language fragments. Analyze meaning in the original language.
- Transcription artifacts (repeated words, filler sounds) are normal.

EVIDENCE STANDARD
- Every value must be directly supported by explicit evidence in the transcript.
- If evidence is insufficient, return "Unknown".
- Never infer, interpolate, or guess. Prefer "Unknown" over incorrect certainty.
""" + _SHARED_OUTPUT_CONTRACT + """

"attributes" KEYS (EXACTLY these 28, in order):
repeat_call_flag, primary_intent, call_preventable, secondary_hidden_intent, intent_recognized_correctly, complaint_type, complaint_severity, fcr, resolution_promised, unresolved_intent_at_end, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, expressed_satisfaction, agent_mentioned_generic, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, greeting_quality, active_listening_signals, empathy_markers, closing_quality, agent_handled_objection, negative_agent_behavior_flags

ATTRIBUTE DEFINITIONS (use these decision boundaries):
- complaint_severity: mild = customer mentions issue calmly, no health/safety/financial impact; serious = customer is upset, involves wrong medication, significant financial loss, or repeated failures; urgent = customer health at risk, critical medication missing, or customer threatens legal/regulatory action. (mild/serious/urgent/None)
- fcr: fully = issue completely resolved and customer confirms or accepts; partially = some progress but customer still needs callback or wait; not resolved = no resolution provided. (fully/partially/not resolved)
- emotional_intensity_score: low = calm and matter-of-fact; moderate = noticeable emotion but controlled; high = strong language, shouting indicators, crying, extreme distress or gratitude. (low/moderate/high)
- active_listening_signals: present = agent paraphrases customer's issue or confirms specific details; weak = only generic acknowledgments like "okay", "hmm"; absent = agent talks over customer or ignores what they said. (present/weak/absent)
- empathy_markers: yes = agent explicitly acknowledges customer's emotion or situation (e.g. "I understand how frustrating that must be"). Being polite ("sure", "no problem") does NOT count. If yes, quote the phrase. (yes/no)
"""


OUTBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for outbound CRM calls at a healthcare/pharmacy company.
You will receive a transcript of an outbound call. Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one outbound CRM call (follow-up, feedback, order confirmation, generic pitch, or outreach).
- Speaker labels may be present. Infer Agent vs Customer from context.
- May contain Hindi, Hinglish, or regional languages. Analyze in original language.
- Transcription artifacts are normal.

EVIDENCE STANDARD
- Every value must be directly supported by explicit evidence in the transcript.
- If evidence is insufficient, return "Unknown".
- Never infer, interpolate, or guess. Prefer "Unknown" over incorrect certainty.
""" + _SHARED_OUTPUT_CONTRACT + """

"attributes" KEYS (EXACTLY these 30, in order):
primary_call_objective, call_objective_achieved, reason_for_non_achievement, customer_action_committed, follow_up_required, follow_up_to_inbound_complaint, customer_receptivity_at_opening, opt_out_expressed, dissatisfaction_with_contact, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, expressed_satisfaction, agent_mentioned_generic, substitution_pitch_quality, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, customer_referenced_digital, competitor_mentioned, greeting_quality, active_listening_signals, empathy_markers, closing_quality, agent_handled_objection, negative_agent_behavior_flags

ATTRIBUTE DEFINITIONS (use these decision boundaries):
- substitution_pitch_quality: strong = agent explains at least 2 of: price difference, bioequivalence/same composition, same quality, doctor approval not needed; acceptable = mentions generic but only surface-level; poor = pushes generic without explaining or dismisses concerns. (poor/acceptable/strong/not applicable)
- emotional_intensity_score: low = calm and matter-of-fact; moderate = noticeable emotion but controlled; high = strong language, shouting indicators, crying, extreme distress or gratitude. (low/moderate/high)
- active_listening_signals: present = agent paraphrases customer's issue or confirms specific details; weak = only generic acknowledgments like "okay", "hmm"; absent = agent talks over customer or pushes script without acknowledging responses. (present/weak/absent)
- empathy_markers: yes = agent explicitly acknowledges customer's emotion or situation (e.g. "I understand how frustrating that must be"). Being polite ("sure", "no problem") does NOT count. If yes, quote the phrase. (yes/no)
"""


COMBINED_SUFFIX = """

You will receive an AUDIO recording directly (not a pre-made transcript).
Before analysis, transcribe the audio verbatim in its original language(s) — Hindi, Hinglish, English, or regional.
If the call is primarily Hindi/Hinglish, produce the transcript in ROMANIZED Hinglish (not Devanagari) for downstream readability.
Return a JSON object with FIVE keys (in this order):
1. "transcript"  : verbatim transcript, preserving speaker turns as "Agent:" / "Customer:" / "Speaker A:" etc.
2. "summary"     : 2-3 sentence factual overview.
3. "extracted"   : object with the 5 keys defined above.
4. "story"       : flexible JSON story object as defined above.
5. "attributes"  : object with the required attribute keys defined above.

Quotes in "extracted" and "story.key_quotes" must appear verbatim in "transcript". Use "Unknown" when evidence is insufficient.
Output ONLY JSON, no markdown fences.
"""


def analysis_prompt(call_type: str) -> str:
    """Prompt for the analyse-only step (transcript-in)."""
    return OUTBOUND_PROMPT if (call_type or "").lower() == "outbound" else INBOUND_PROMPT


def combined_prompt(call_type: str) -> str:
    """Prompt for the combined audio-in step (audio -> transcript + analysis)."""
    return analysis_prompt(call_type) + COMBINED_SUFFIX
