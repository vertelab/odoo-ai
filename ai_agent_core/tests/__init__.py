# -*- coding: utf-8 -*-
from . import _config_param_guard  # noqa: F401 (test-helper)
from . import test_init_types
from . import test_ai_memory_pgvector
from . import test_ai_memory_okf_format
from . import test_init_types_overhaul
# from . import test_provider_resolution  # AVSTÄNGD: kräver `tenacity`, som
# saknas på minionen. tenacity står i /usr/share/odoo-ai/requirements.txt men
# har aldrig installerats — samma rotorsak som de 11 andra saknade paketen.
# Modulen importeras inte heller av core/provider.py i drift: felet syns som
# 99 tysta "No module named 'tenacity'" i Odoo-loggen sedan 23 aug.
# Sätts på igen när beroendet är installerat.
# OKF-mixins kontrakt (F4.1–4.4, D3/D4). Filen fanns men var aldrig
# importerad — samma fälla som test_workspace och test_graph_executor:
# testerna kördes aldrig, vilket är varför det adaptiva taket och den
# garanterade andelen kunde sakna röd test.
from . import test_okf_mixin
from . import test_okf_memory
from . import test_companion_memory
from . import test_company_default_coworker
from . import test_default_coworker_resolution
from . import test_okf_fail_closed
from . import test_okf_owner_scoping
# Ägar-åtgärden bakom smartknapparna (okf-smart-buttons F2.2).
from . import test_okf_owner_action
# res.*-källorna når cronen (okf-smart-buttons F4.5). Hoppar sig själv när
# base_ai inte är installerad — bryggan bor i odoo-base.
from . import test_okf_base_ai_cron
from . import test_okf_batched_embedding
from . import test_okf_access_selection
from . import test_core_domain_purity
from . import test_okf_embedding
from . import test_session_summary
from . import test_session_title
from . import test_session_memory_bridge
from . import test_coworker_dispatch_owner
from . import test_memory_consolidation
# Retention är en VERKSTÄLLD frist (memory-retention-enforcement):
# retention_days deklarerades i data men lästes av ingen kod.
from . import test_retention_enforcement
from . import test_okf_dirty_bridge
from . import test_okf_cron_transaction
from . import test_okf_notify_trigger
from . import test_okf_dirty_self_reignite
from . import test_okf_hybrid_search
from . import test_okf_document_view
from . import test_okf_search_no_silent_fallback
from . import test_injection_semantic
from . import test_stream_teardown
from . import test_planning_tools_state
from . import test_classify_cache_weak
from . import test_okf_visible_to
from . import test_okf_query
from . import test_lineage
from . import test_odoo_model_tools
from . import test_odoo_model_tools_scenarios
from . import test_tool_access
from . import test_coworker_hitl
from . import test_agent_runtime
from . import test_personal_memory
from . import test_agent_model_resolution
from . import test_external_dispatch
from . import test_hitl_routing
from . import test_partner_enrichment
from . import test_use_cases
from . import test_channel
# Karaktäriseringstester för kanalerna (channel-adapter-wiring 1.1-1.4):
# beteendet FÖRE migreringen till process_item(), oförändrat efter.
from . import test_mail_channel_characterization
from . import test_chat_channel_characterization
from . import test_pwa_push_triggers
from . import test_pi_session_link
# Gateway-sessionsidentiteten (gateway-anropseffektivitet D1): stabilt id
# skilt från visningsnamnet, så korrelationen mot gateway-loggen matchar.
from . import test_gateway_session_identity
# x-bf-session-id på Pi-proxyn, namngivningen och eftermälet (T/12802).
from . import test_bifrost_session_header_wiring
# Katalogcache + circuit breaker (gateway-anropseffektivitet D2-D4).
from . import test_gateway_catalog_breaker
# pi-message-persist-dedup: samma Pi-post ger en rad, retry-anrop bevaras.
from . import test_pi_message_dedup
# session-observability: Pi:s `toolResult` normaliseras till `tool` i BÅDA
# riktningarna (till providern och till databasen).
from . import test_pi_role_normalization
# session-observability: stängning är en händelse (close_event) och en stängd
# session återöppnas när en ny tur kommer — annars fångar idle-cronen den
# aldrig igen.
from . import test_session_lifecycle
# tools/run coworker-kontext (T/11533): steg 1-prioritering + de
# separerade felmeddelandena (Unknown tool vs not available).
from . import test_tools_run_coworker_context
from . import test_search_settings
from . import test_scheduled_run_failure
from . import test_bifrost_key_resolution
from . import test_openai_api_compaction
# Identitetskopplingar på ai.coworker (coworker-access-identity-sync):
# employee_id / chat_user_id / partner_id samordnas dubbelriktat.
from . import test_coworker_identity_sync
from . import test_session_memory
from . import test_tool_errors
from . import test_write_verify
from . import test_tool_self_correction
from . import test_document_page_acceptance
from . import test_tool_selection
from . import test_round_limit
from . import test_skill_experience
from . import test_daily_budget
from . import test_web_ui_context
from . import test_session_history_relevance
from . import test_actionable_errors
from . import test_ssrf_guard
from . import test_extract
from . import test_content_verification
from . import test_stream_turn_persist
# Tidsmätning per tur (kanalprestanda): TTFT, längsta uppehåll,
# strömningstid på assistentraden + aggregerbarhet per init_type.
from . import test_channel_timing
# Jämförelseverktyget tests/perf/measure_channels.py (kanalprestanda 5.1-5.5):
# insamling, rapport och omätt-grind — annars är "reproducerbart" ett påstående.
from . import test_measure_channels
from . import test_message_role
from . import test_tool_name_sanitization
# WebUI:s token-/kostnadsvisning (restore-webui-token-usage 6.1-6.3).
# usage-blocket i thread_get, bokföringen på assistant-raden och
# dubbelbokningsskyddet i _save_client_response.
from . import test_webui_token_usage
# SSE-generatorernas namnbindning (NameError i _cr_holder, 2026-10-11).
# Filen MÅSTE importeras här — annars körs den aldrig. Det är samma fälla
# som test_workspace och test_graph_executor ovan föll i.
from . import test_context_limits_and_titles
from . import test_stream_keepalive
from . import test_stream_scope_bindings
# Specialist-skills i SSE-generatorn (session 31841: Cursor already closed).
# Filen MÅSTE importeras här — annars körs den aldrig.
from . import test_stream_specialist_skills_hoist
from . import test_explicit_agent_tools
from . import test_builtin_fallback_removal
from . import test_record_context
from . import test_agent_identity
# Workspace/PARA + L2/L3 distillation. This file was never imported, which is
# why the _add()/ensure_one() regression in executive_summary.py (nightly
# distillation cron, server action #2848) shipped without a red test.
from . import test_workspace
from . import test_coworker_delegation
from . import test_coworker_agent_model
# Graf-skrivvägen (odoo-mind-graph-write-path). Filen fanns men var aldrig
# importerad — samma mönster som test_workspace ovan: testerna kördes
# aldrig, vilket är varför en tom graf (0 noder, last_sync=NULL) kunde
# förbli oupptäckt.
from . import test_graph_executor

# Handover (pi-session-handover): tillståndet på sessionen, de tre
# avbrottsformerna, behörighetsgränsen och mode-förslaget.
from . import test_handover

# org-goal-integrity: ägarkedja, onboarding-kaskad, heartbeat målval,
# AI-chefens utförarval och avdelningens ansiktslistor.
from . import test_org_goal_integrity

# schemalagt-arbete (heartbeat-scheduled-work): scheduled_at, dispatchern
# (delad pool, två tak), heartbeat som cron.task, mottagbarhetsbesked och
# behörighetsstyrd aktivering.
from . import test_scheduled_work

# coworker-form-performance: en aggregering i stället för fyra loopar,
# lineage-tabellen och de tre räknarnas semantik.
from . import test_token_totals
from . import test_session_object_lineage
from . import test_session_object_navigation
from . import test_coworker_counters

# coworker-session-smart-button: räknaren mäter månaden, listan visar allt.
# `_session_domain` är EN definition av månaden — delad av räknaren och
# sökvyns `this_month`-filter — så att siffran och listan inte kan glida isär.
from . import test_session_smart_button

# session-machine-and-filter: sessionens körplats (`machine`). Satt vid
# skapande — Pi:s hostname eller `Odoo` — och aldrig överskrivet av en resume.
from . import test_session_machine

# fix-personal-memory-budget-scope D5: stilleståndsvarningen och budget-scopet.
# Filerna fanns men var inte importerade — samma fälla som test_okf_mixin och
# test_workspace: testerna körs aldrig, vilket är varför varningen kunde sakna
# en röd test medan kön stod still i 3 dygn.
from . import test_okf_stall_warning
from . import test_okf_temporal_resolver
from . import test_okf_temporal_contract
from . import test_okf_temporal_chain
from . import test_okf_personal_budget_scope

# budget-kanaler (2026-10-27): dagsbudgeten nådde bara 2 av 4 kanaler.
from . import test_budget_channels
# HITL-grinden på /ai/v1/tools/run (ai-agent-core-fault-remediation A3).
# Vägen byggde ToolRegistry och körde tool.execute() utan PermissionEngine —
# de hårda stoppen (odoo_call_method/odoo_unlink) gällde inte där.
from . import test_tools_run_gate
# Strukturtest: varje körväg har samma godkännandegrind
# (init-type-execution-parity). run_stream() exekverade verktyg utan
# PermissionEngine — de hårda stoppen gällde inte på web-UI:ts väg.
from . import test_execution_parity
# Callback-hemlighet + API-nyckelbindning (ai-agent-core-fault-remediation A2/A3).
# Default-hemligheten 'CHANGE_ME_IN_PILLAR' autentiserade vem som helst, och
# vilken giltig API-nyckel som helst kunde läsa vilken session som helst.
from . import test_callback_auth_binding
# Publika /ai/*-rutter: ägarkontroll + åtkomstprövning (A4/A5/A8).
# Rutterna slog upp med sudo() utan att jämföra mot användaren — vem som
# helst kunde läsa/radera/plantera filer i någon annans tråd.
from . import test_public_route_ownership
# A6 (poll-tidsgräns) + B1 (dedupe på tool_call_id).
from . import test_interrupt_poll_and_tool_dedupe
# B2: unik sekvens per session. Migrationen 18.0.1.334 städar dubbletter
# FÖRE constrainten — annars faller ALTER TABLE vid uppgradering.
from . import test_session_line_sequence
# B3: checkpoint/outcome-callbacks i linear, conference och specialist-vägen.
from . import test_loop_callbacks_all_modes
# B4/B6: AutoInterruptHandler fail-closed + select_interrupt_handler kopplad.
from . import test_auto_interrupt_handler_approval
from . import test_hitl_selector_wiring
# B5: HITL utan session — felet ska vara lokaliserbart.
from . import test_hitl_without_session
# B7: provider-livscykel — _run_provider stänger httpx-klienten.
from . import test_provider_lifecycle
# B8: signerad _ai_auto_approve (HMAC bunden till sessionen).
from . import test_auto_approve_signature
# B9/B10: en sekvensstrategi (_next_session_sequence) i hela turen.
from . import test_sequence_strategies
# B11: personal memory — input_type + model, samt backfill.
from . import test_personal_memory_embedding
# B12: ai_memory — död fältgren bort, ingen tyst modellnedladdning.
from . import test_memory_embedding_backend
# fix-memory-vector-dimension: vector(1024) + ivfflat på alla minnesmodeller.
from . import test_memory_vector_dimension
from . import test_pgvector_persistence
# C: hygien — _parse_skill_md med YAML-fortsättning.
from . import test_skill_md_parsing
# wire-orphaned-core-mechanisms 3–6: eval-persistensen (ai.eval.case/run/
# result), befordran session → fall (HITL), eval-cronen och kaizen-fyndet
# när accuracy sjunker. Utan dessa tester är core/eval.py åter oanvänd.
from . import test_eval_pipeline
# unattended-standing-rules: stående regler läses av ALLA obevakade vägar,
# inte bara cron. Utan testerna är buggen osynlig — en regel som bara en av
# fyra vägar ser ser ut att fungera.
from . import test_standing_rules

# test-suite-baseline 2.1/2.2: grinden som jämför en svitkörning mot
# BASELINE.md. Utan den är baslinjen en påminnelse, inte en grind.
from . import test_baseline
# Verktyget push_notification (push-notification 1.1): mottagare,
# negativa svar, ingen påhittad leverans.
from . import test_push_notification_tool
# Push vid tur-slut (push-notification 2.1-2.3): aktivitetsgrinden,
# stream-finaliseringen och dubblettskyddet.
from . import test_turn_end_push
# Avisering när ett schemalagt jobb är klart (push-notification 3.1-3.3).
from . import test_task_requester_notification
# Grindens egen mekanism (test-baseline-determinism 4.1-4.5): stabilitet
# ur flera loggar, vandrande fäller inte, befordran fäller.
from . import test_baseline_gate

# De två filerna nedan saknades här helt — verifierat med `git log -S`:
# noll träffar i hela historiken, alltså hade de aldrig kört. Red-team-sviten
# bevakar core/trust.py och struktur grindarna bevakar *var* kod får byggas.
# Utan importen är båda dokumentation, inte tester.
from . import test_trust_redteam
from . import test_structural_gates

# ── Importerade 2026-11-05 ────────────────────────────────────────────
# Dessa 13 filer saknades helt i listan ovan. `git log -S` gav noll träffar
# för var och en i hela historiken — de hade aldrig kört. Att de importeras
# nu är inte samma sak som att de är gröna: de kan ha legat döda i månader.
# Kör dem, rätta eller radera, en i taget.
from . import test_budget_hard_cap
from . import test_buzz_workspace
from . import test_company_memory
from . import test_core
from . import test_loop_constructor_contract
from . import test_memory_governance
from . import test_memory_learning_nudging
from . import test_openworker_gate
from . import test_orchestration_types
from . import test_personal_memory_sources
from . import test_provider_resolution
from . import test_session_accounting
from . import test_tool_history_consumers

# kaizen-report-visibility: veckostatistiken räknas ur session-lines vid
# visning (compute, inte lagrat). Utan testet är det bara ett påstående att
# percentilerna hoppar över omätta rader.
from . import test_kaizen_statistics

# session-line-dimensions: agent/skill/verktyg på raden. Fälten fanns men
# fylldes aldrig — testerna bevakar att de nu fylls där det är sant.
from . import test_session_line_attribution

# provider-transient-retry: klassificering + backoff + retry mitt i stream.
# Utan dessa tester är retryn osynlig — den enda retry som fanns satt på
# anslutningen och kunde inte se svarskroppen (se ändringens proposal).
from . import test_provider_transient_retry

# session-line-compact-list: listvyns förhandsvisning (`content_preview`).
# Bevisar att en lång rad blir en visuell rad, att klippet sker i Python (så
# det även gäller i export) och att sökningen fortfarande går mot `content`.
from . import test_session_line_preview
from . import test_session_history_tool_pairing
from . import test_tool_call_quality
from . import test_turn_quality_verdict
from . import test_discuss_channel_membership

# cron-task-result-ai: de fyra tunga cron-tasksen rapporterar objekt,
# räknare och tokens i kontraktsformen (cron_tick `_parse_result`), i
# stället för att returnera en summa eller ingenting.
from . import test_cron_task_result

# hitl-approval-channel-recursion: `_handler_for_uuid` anropade sig själv →
# oändlig rekursion → /ai/interrupt/poll svarade 500 → godkännandekanalen för
# /ai/v1/tools/run död (odoo_call_method/odoo_unlink nekades alltid). Utan
# dessa tester kan självanropet smyga tillbaka obemärkt.
from . import test_handler_for_uuid_recursion

# hitl-approval-channel-transaction: godkännandeposten skrevs i tools/run-
# transaktionen (ocommittad, osynlig för poll i en annan worker) och väntan
# läste bara sin egen minnesdict. Posten skrivs/läses nu i en egen committad
# transaktion (_approval_env / take_db_decision).
from . import test_approval_cross_worker

# legacy-okf-indexer-duplicates: de sex legacy-indexerarna skrev samma poster
# som ai_okf_index_dirty med en egen nyckelrymd (`partner,<id>` ...). Nu är de
# avstängda, website_ai autoinstallerar och migrationen 18.0.2.0.125 arkiverar
# de befintliga dubbletterna (arkivera, inte radera).
from . import test_legacy_okf_indexer_duplicates

# fix-systemtoken-factor: cronen skriver `sys_multiplier` (den är en lagrad
# compute vars @api.depends inte innehåller kalibreringsfälten), avvikelsen
# mellan lagrad faktor och underlag syns, och en modell utan pris (faktor 0.0)
# vinner inte "billigaste modellen".
from . import test_systemtoken_calibration
