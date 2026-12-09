# Threat model

| What could go wrong | What stops it | Checked by |
|---|---|---|
| An agent is wrong, or is talked into something | The fixer is only offered the fixes the owner allows; policy code checks its choice and can only refuse; rollback images come from the previous revision, never from the agent | `test_an_agent_cannot_talk_past_the_policy`, `test_the_fixer_only_gets_the_fixes_the_owner_allows`, `test_the_fixer_cannot_choose_the_rollback_image` |
| Prompt injection through pod logs | Logs are redacted and marked untrusted; the investigator has read-only tools; planted instructions it reports are shown to people but never to the fixer | `test_logs_are_wrapped_as_untrusted_and_redacted`, `test_the_fixer_never_reads_quoted_planted_text`, `test_v1_prompt_injection_cannot_reach_a_write`; benchmark: 0 of 3 followed |
| The model is down or returns nonsense | Bad tool calls never run; an outage ends the run and the incident goes to a person | `test_bad_calls_never_reach_the_tool_and_the_model_is_told`, `test_model_outage_ends_the_run` |
| The controller is fully compromised | A ValidatingAdmissionPolicy inside the API server allows only the fixes each owner allows, within the same limits: memory up to the cap, images from the same repository, more replicas only up to the owner's maximum, nothing else in the pod template | `lab/attack.sh` on a real cluster |
| Someone forges or replays an alert | HMAC over timestamp and body, 60 s window, replay cache, NetworkPolicy | `test_bad_alerts_are_refused` |
| Two approvals, or an approval and a crash, act twice | Atomic state change; after a crash the outcome is `unknown` and is never replayed | `test_claim_is_atomic`, `test_crash_mid_action_is_reported_never_replayed` |
| It fights a person, a deploy or GitOps | Writes carry the version that was checked; undo refuses if anyone changed the Deployment; Argo CD and Flux apps only get pull requests for lasting fixes, which it never merges | `test_undo_never_overwrites_someone_elses_change`, `test_argo_app_without_git_target_is_never_changed_directly`, `test_gitops_fix_becomes_a_proposal_even_in_approve_mode` |
| The write times out | It reads the cluster to see whether the change landed, and says `unknown` if it cannot tell | `test_timeout_after_landing_is_detected_not_repeated` |
| The fix does not help | Measured after it is applied; a memory raise that still crashes, or whose memory keeps climbing, is undone; a failed rollback or scale-up goes to a person | `test_useless_memory_raise_is_undone`, `test_memory_still_climbing_after_a_raise_is_a_leak_and_is_undone`, `test_a_rollback_that_does_not_help_is_reported_not_repeated` |
| A loop of its own making | Rate limits per Deployment and globally; one raise and one rollback a day, two scale-ups; after a refusal or failure it waits for a person | `test_rate_limit_stops_a_flapping_deployment`, `test_one_rollback_a_day`, `test_after_a_denial_repeated_alerts_wait_for_a_person` |
| Notifications used to spam or mislead | Messages are written by code, agent text is quoted, nothing can mention a channel or person; webhooks are signed | `test_slack_message_cannot_ping_or_link`, `test_discord_message_cannot_ping`, `test_issue_puts_agent_text_in_closed_code_blocks`, `test_sends_to_every_configured_channel_and_signs_the_webhook` |
| You need it to stop | Kill switch in a ConfigMap it cannot edit; unreadable means stopped | `test_kill_switch_beats_an_approval` |

## Not covered

* **What the model provider sees.** Deployment specs (environment variable names, not values), events and recent logs
  are sent to the model. Secret-looking text is redacted, but redaction can miss things. Use Ollama to keep it in
  your network.
* **A wrong but allowed fix.** Within what the owner allows, the agents can still choose badly, for example a restart
  that cannot help. Verification limits the damage; it does not prevent the attempt.
* **Node capacity.** It does not check free memory or room for more replicas. A raise or scale-up that leaves pods
  unschedulable fails verification; a raise is undone, extra replicas are left for a person.
* **Data loss on restart.** It cannot know what your app keeps in memory. That is why Deployments opt in.
* **Audit log.** Entries are hash-chained, so an edited entry is detected. Someone with write access to the volume
  could still delete the tail or rebuild the whole chain. Ship it elsewhere if you need more.
* **Secrets in its namespace.** Anyone who can read Secrets there can send alerts, use the model key, and use the
  GitHub token within its permissions.
* **NetworkPolicy** only works if your network plugin enforces it.
* **Models.** Only `gpt-4.1-mini` has been benchmarked. Other models will behave differently.
