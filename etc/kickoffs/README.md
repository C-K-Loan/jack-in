# kickoff templates
The monolith hardcodes ~900-char kickoff/comms-policy strings inside code (cct:204, 218,
798, 2256). They move here as templates with `${name} ${project} ${fleet} ${peers}` vars:
  fleet.tmpl              — cct up claude kickoff (monolith 798)
  register-opencode.tmpl  — engine_set_title opencode inject (204)
  register-codex.tmpl     — codex short single-line inject (218 — MUST stay one line: long
                            pastes flip codex into multi-line mode and Enter stops submitting)
  branch.tmpl             — advisor branch kickoff (2256)
Site override: ~/.config/cct/kickoffs/<same-name> wins. Comms/escalation policy is the install's own
content — standalone installs get neutral defaults.
