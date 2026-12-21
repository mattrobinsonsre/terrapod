package mcpserver

import (
	"context"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// ptrTrue / ptrBool are for the *bool annotation + request fields.
func ptrBool(b bool) *bool { return &b }

// readOnly marks a tool as non-mutating (Observe tools).
var readOnly = &mcp.ToolAnnotations{ReadOnlyHint: true}

// destructive marks a tool that can change or destroy real infrastructure, so
// an MCP host surfaces a confirmation — mirroring the UI's confirm-on-mutation
// policy.
var destructive = &mcp.ToolAnnotations{DestructiveHint: ptrBool(true)}

// mutating marks a tool that writes but does not itself change or destroy
// infrastructure — it creates a record, edits a setting, or ends a run.
//
// It exists so that "this writes, and is not destructive" is a stated decision
// rather than a missing field. An unannotated tool is indistinguishable from a
// read-only one to a host deciding whether to ask the operator first, and ten
// mutating tools shipped that way (GHSA-3g53-5gw3-hh42). Every tool carries an
// annotation, enforced by TestEveryToolIsAnnotated.
var mutating = &mcp.ToolAnnotations{DestructiveHint: ptrBool(false)}

// registerAct adds the gated "Act" tools — queue a run and drive its lifecycle.
// Everything goes through the normal server-side run lifecycle: no bypass of
// plan-only, policy, VCS-apply rules, or RBAC. The token's capabilities decide
// what actually succeeds.
// lifetimeUpdate turns a tool's one-pointer lifetime input into the SDK's three-state
// update field (#2782).
//
// The SDK deliberately carries no sentinel -- its double pointer keeps "omit", "clear"
// and "set" structurally distinct, because the Terraform provider needs that precision
// and encoding presence in a value is what the server's own write path takes care to
// avoid. So the translation happens HERE, at the one boundary that can document it.
//
// A tool input cannot use the same shape: an agent sending JSON null and an agent
// omitting the key both arrive as a nil pointer, so there would be no way to ask for a
// clear at all -- and clearing is the only way to hand a grant back to the deployment
// default once it has named a lifetime of its own. 0 carries it instead, and 0 is safe to
// overload precisely because the write boundary refuses it as a lifetime: it can never
// collide with a value somebody meant to store. Both field descriptions say so outright
// and the catalogue golden freezes them, so the convention cannot drift away from what an
// agent is told.
func lifetimeUpdate(v *int64) **int64 {
	if v == nil {
		return nil // omit the attribute; the stored value stands
	}
	if *v == 0 {
		var null *int64
		return &null // send JSON null; clear it back to inheriting
	}
	return &v
}

func registerAct(s *mcp.Server, c *terrapod.Client) {
	// ── terrapod_module_autodiscovery_rule_scan ──────────────────────
	type moduleRuleSelectionIn struct {
		Repository string `json:"repository" jsonschema:"the repository's path (org/repo) or URL"`
		// Omitted means every candidate in the repository.
		Subdirectories []string `json:"subdirectories,omitempty" jsonschema:"register only these candidate directories in it (the root is the empty string); omit for all of them"`
	}
	type moduleRuleScanIn struct {
		RuleID string `json:"rule_id" jsonschema:"the rule id (modrule-...)"`
		// Omitted means every candidate; a list registers just those.
		Subdirectories []string `json:"subdirectories,omitempty" jsonschema:"for a single-repository rule: register only these candidate directories (the repository root is the empty string); omit to register every candidate"`
		// For an org-wide rule: which repositories, and optionally which directories in each.
		Selections []moduleRuleSelectionIn `json:"selections,omitempty" jsonschema:"for an org-wide rule (or naming a single-repository rule's one repository): the repositories to register from, each with optional subdirectories; omit to register from every repository, up to a 1000-candidate cap"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_module_autodiscovery_rule_scan",
		Description: "Register the modules a module autodiscovery rule finds — every candidate, or a chosen subset: `subdirectories` for a single-repository rule, `selections` (repositories, " +
			"each with optional subdirectories) for an org-wide rule, which registers from what the poller last found. Run terrapod_module_autodiscovery_rule_preview first and confirm the choice " +
			"with the user. With no subset an org-wide rule registers up to 1000 candidates and then STOPS on a repository boundary — it does not necessarily register every candidate of every repository, and this tool exposes no cursor to resume with, so on a large estate treat one call as partial and say so rather than reporting the registry complete. Candidates already registered, or whose name is taken, are skipped and " +
			"reported. It creates registry modules; it does not touch infrastructure. Platform admin only.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in moduleRuleScanIn) (*mcp.CallToolResult, *terrapod.ModuleAutodiscoveryScan, error) {
		if in.RuleID == "" {
			return errText("rule_id is required"), nil, nil
		}
		if len(in.Selections) > 0 {
			if in.Subdirectories != nil {
				return errText("pass subdirectories or selections, not both"), nil, nil
			}
			sel := make([]terrapod.ModuleAutodiscoverySelection, 0, len(in.Selections))
			for _, s := range in.Selections {
				if s.Repository == "" {
					return errText("each selection needs a repository"), nil, nil
				}
				sel = append(sel, terrapod.ModuleAutodiscoverySelection{Repository: s.Repository, Subdirectories: s.Subdirectories})
			}
			scan, err := c.ScanModuleAutodiscoveryRuleSelections(ctx, in.RuleID, sel)
			if err != nil {
				return errResult(err), nil, nil
			}
			return nil, scan, nil
		}
		scan, err := c.ScanModuleAutodiscoveryRule(ctx, in.RuleID, in.Subdirectories)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, scan, nil
	})

	// ── terrapod_run_create ──────────────────────────────────────────
	type runCreateIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) to queue the run against"`
		// PlanOnly defaults true — a speculative plan that never applies. Set
		// false to request an apply-capable run (still gated: VCS-connected
		// workspaces reject CLI applies; non-VCS honour auto_apply/confirmation).
		PlanOnly  *bool  `json:"plan_only,omitempty" jsonschema:"plan only, no apply (default true — the safe choice)"`
		IsDestroy bool   `json:"is_destroy,omitempty" jsonschema:"plan a destroy (tear-down) run"`
		Message   string `json:"message,omitempty" jsonschema:"an optional human message describing why"`
		AutoApply *bool  `json:"auto_apply,omitempty" jsonschema:"auto-apply on success. Omit to use the workspace setting. Passing true does NOT mean 'use the workspace setting' — on a workspace configured with a conditional mode (create / create_update) an explicit true maps the run to 'always', applying it past a guardrail the operator set, including a plan containing destroys. Only pass it when you intend that for this one run."`
		Refresh   *bool  `json:"refresh,omitempty" jsonschema:"refresh state before planning (default true)"`
		// A configure has no plan-only form, so plan_only MUST be false with
		// it -- the server refuses the pair rather than ignoring one.
		IsConfigure bool `json:"is_configure,omitempty" jsonschema:"run the workspace's ANSIBLE PLAYBOOK against its inventory instead of a terraform/tofu plan or apply. THIS CHANGES REAL HOSTS -- it can restart services, rotate credentials and reboot machines -- and there is no plan to review first, so only set it when the user has explicitly asked for a configure. Requires plan_only=false and a workspace that declares a configure operation (configure_enabled), or the server answers 422. Narrow it with limit before running it against a whole fleet"`
		// Three-state, and the pointer is what carries it: an absent field
		// must not be sent as false, or every configure-after-apply workspace
		// silently stops producing a composite.
		ConfigureAfterApply *bool  `json:"configure_after_apply,omitempty" jsonschema:"whether THIS run's apply is followed by an Ansible configure, overriding the workspace's standing configure_after_apply setting for one run. OMIT IT to leave the workspace to decide, which is almost always what you want. true runs plan, apply AND configure in one run -- so it changes real hosts after changing real infrastructure, and the configure half has no separate review point; only set it when the user has asked for all three. false runs plan and apply and SKIPS the configure on a workspace that normally runs it, which is the way to do just the first two phases. true is refused with a 422 on a plan-only or destroy run (there is no apply for a configure to follow) and on a workspace that declares no configure operation"`
		Playbook            string `json:"playbook,omitempty" jsonschema:"the playbook this configure runs, relative to the workspace's config_directory. Omit to use the workspace's default_playbook. A workspace MAY bound this with a playbooks allow-list, in which case anything outside it is refused 422 with the permitted set named -- read the workspace's playbooks via terrapod_workspace_get rather than guessing. Only valid with is_configure"`
		// The CLI's -var equivalent. Per-run, and higher precedence than the
		// workspace's own variables for this run only -- it does not edit them.
		Variables map[string]string `json:"variables,omitempty" jsonschema:"variables for THIS run only, as a key/value map -- the equivalent of the CLI's -var. They take precedence over the workspace's own variables for this run and do not change them. A key pinned by a priority variable set is REFUSED with an error naming it, rather than silently ignored, so an operator guardrail cannot be overridden here. Values are stored encrypted and are never read back, so pass a secret only when the run genuinely needs one"`
		Limit     string            `json:"limit,omitempty" jsonschema:"ansible --limit for this configure: which hosts, groups or patterns it reaches. Omit to use the workspace's default_limit, which may itself be empty meaning THE WHOLE INVENTORY. Read the resolved inventory with the limit first (terrapod_inventory_resolved) to see what it would target. Only valid with is_configure"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_create",
		Description: "Queue a run against a workspace. Defaults to PLAN-ONLY (a safe speculative plan) — inspect the result with terrapod_run_get / terrapod_run_plan_json before applying. " +
			"Set plan_only=false only when the user explicitly wants to apply; the server still enforces gating (VCS workspaces block CLI applies; policy + auto-apply rules apply). " +
			"Set is_configure=true for an ANSIBLE configure instead: it runs a playbook against real hosts with no plan to review, so it needs the same explicit approval an apply does. Returns the created run.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runCreateIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		planOnly := true
		if in.PlanOnly != nil {
			planOnly = *in.PlanOnly
		}
		run, err := c.CreateRun(ctx, terrapod.CreateRunRequest{
			WorkspaceID: in.WorkspaceID,
			PlanOnly:    planOnly,
			IsDestroy:   in.IsDestroy,
			Message:     in.Message,
			AutoApply:   in.AutoApply,
			Refresh:     in.Refresh,
			IsConfigure: in.IsConfigure,
			// Passed straight through, nil and all: the SDK sends the key only
			// when non-nil, which is what preserves the third state.
			ConfigureAfterApply: in.ConfigureAfterApply,
			Playbook:            in.Playbook,
			Limit:               in.Limit,
			Variables:           in.Variables,
		})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, run, nil
	})

	// ── terrapod_run_apply ───────────────────────────────────────────
	type runIDIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-...) to act on"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_apply",
		Description: "Confirm a PLANNED run so it applies — this changes real infrastructure and is effectively irreversible. Only call after the user has reviewed the plan and explicitly approved the apply. " +
			"Fails (gated) if the workspace is VCS-connected, manually locked, or the user's RBAC lacks apply.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runIDIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		run, err := c.ApplyRun(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, run, nil
	})

	// ── terrapod_run_discard ─────────────────────────────────────────
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_discard",
		Description: "Discard a planned run without applying it (it will not change infrastructure). Use when a plan should not proceed.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runIDIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		run, err := c.DiscardRun(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, run, nil
	})

	// ── terrapod_run_cancel ──────────────────────────────────────────
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_cancel",
		Description: "Cancel a non-terminal run (pending/planning/applying). Stops in-flight work; does not roll back an apply already completed.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runIDIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		run, err := c.CancelRun(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, run, nil
	})

	// ── terrapod_run_retry ───────────────────────────────────────────
	// Its own input type rather than the shared runIDIn: adding the field there
	// would put an Ansible-only flag on terrapod_run_apply and every other run
	// action, and change their input_schema in the frozen catalogue for nothing.
	type runRetryIn struct {
		RunID                string `json:"run_id" jsonschema:"the run id (run-...) to act on"`
		OnlyOutstandingHosts bool   `json:"only_outstanding_hosts,omitempty" jsonschema:"Ansible configure runs only: retry just the hosts this configure did NOT configure, instead of its whole limit. The remainder is computed server-side by subtracting the hosts that finished from the run resolved-inventory artifact, so it includes hosts the play never reached as well as the ones that failed. Refused with 422 when the run is not a configure, and when nothing is outstanding - an empty limit would mean every host in the inventory, so there is no silent no-op here."`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_retry",
		Description: "Retry a finished run: queue a NEW run with the same configuration version and options (targets, replace, refresh, destroy) as the original, and return the new run — follow it with terrapod_run_get / terrapod_run_logs using the returned id. " +
			"Only a terminal run (errored, canceled, discarded, applied) or a plan-only run left at planned can be retried; anything else returns the server's error unchanged. " +
			"A plan-only or speculative PR plan retries as plan-only. An apply-capable run retries as apply-capable and follows the workspace's own auto-apply setting, so on a workspace that auto-applies the new run WILL apply: treat that like terrapod_run_create with plan_only=false, and only with the user's explicit approval. " +
			"Needs the same permission as queuing that kind of run: run:plan for a plan-only run, run:apply for an apply-capable one, run:apply-destroy for a destroy. " +
			"For an Ansible CONFIGURE run that configured some hosts and not others, pass only_outstanding_hosts=true to retry just the ones left: that is a NARROWER action than a plain retry, not a riskier one, and it is the right call after a partial configure. Without it the whole limit runs again.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runRetryIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		var run *terrapod.Run
		var err error
		if in.OnlyOutstandingHosts {
			run, err = c.RetryRunOutstandingHosts(ctx, in.RunID)
		} else {
			run, err = c.RetryRun(ctx, in.RunID)
		}
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, run, nil
	})

	// ── terrapod_run_security_scan_override ──────────────────────────
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_security_scan_override",
		Description: "Override a run's blocking IaC security scan so it can proceed despite failed/errored findings. Requires the `run:override` capability on the workspace. A run held in planning by an enforced scan is re-driven immediately. Use deliberately — this bypasses a security gate; prefer fixing the finding or adding a skip rule.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runIDIn) (*mcp.CallToolResult, *terrapod.SecurityScan, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		sc, err := c.OverrideRunSecurityScan(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, sc, nil
	})

	// ── terrapod_run_ai_policy_override ──────────────────────────────
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_ai_policy_override",
		Description: "Release a run held by the AI policy gate so it can proceed despite a deny or an unreachable verdict. " +
			"Requires the `run:override` capability on the workspace. A run still held in planning is re-driven immediately. Use deliberately — this " +
			"bypasses a governance gate; read the verdict's reasons first and prefer fixing what they name. Also releases a " +
			"run held with NO verdict recorded -- the summariser never ran, or failed before ruling -- which is the case " +
			"a mandatory gate cannot otherwise escape. That records an explicit no-verdict override rather than a pass.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runIDIn) (*mcp.CallToolResult, *terrapod.AIPolicyEvaluation, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		e, err := c.OverrideRunAIPolicy(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, e, nil
	})

	// ── terrapod_policy_check_override ───────────────────────────────
	type policyCheckIDIn struct {
		CheckID string `json:"check_id" jsonschema:"the policy check id (polchk-...), from terrapod_run_policy_checks"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_policy_check_override",
		Description: "Override a soft_failed policy check so the run it holds can proceed: the OPA check overrides every failed " +
			"policy set on the run, the scan check overrides the security scan. Requires the `run:override` capability on the workspace. The run is moved on " +
			"at once; it applies only if it would have without the gate (auto-apply, or a later confirm). Use deliberately — " +
			"this bypasses a governance gate; read the check's output first and prefer fixing the configuration.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in policyCheckIDIn) (*mcp.CallToolResult, *terrapod.PolicyCheck, error) {
		if in.CheckID == "" {
			return errText("check_id is required"), nil, nil
		}
		pc, err := c.OverridePolicyCheck(ctx, in.CheckID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, pc, nil
	})

	// ── terrapod_deleted_workspace_restore ───────────────────────────
	type restoreIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the id of the DELETED workspace to recover, from terrapod_deleted_workspace_list; either the bare uuid or the ws- prefixed form"`
		Name        string `json:"name,omitempty" jsonschema:"optional name for the recovered workspace; when omitted the original name is reused, suffixed if it has since been taken. Must start with a letter or number and contain only letters, numbers, hyphens and underscores"`
		Force       bool   `json:"force,omitempty" jsonschema:"restore again even though this deletion has already been restored. Only set this when the earlier restored workspace is known to be gone — otherwise it produces a second live workspace over the same infrastructure"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_deleted_workspace_restore",
		Description: "Recover a deleted workspace's state into a NEW workspace. Requires platform admin. " +
			"This is a salvage operation, not an undo, and should be presented to the user that way: it creates a " +
			"workspace with a NEW id (the original is not revived), it comes back INERT with auto-apply and drift " +
			"detection off and the VCS connection not re-attached, and variables and run history do not come back — " +
			"only the state. The response's `suppressed` and `dropped-references` say what was deliberately left off " +
			"for the user to re-enable deliberately. Lineage and serial ARE preserved exactly, so the recovered " +
			"workspace continues the original state rather than starting a new one. Fails with a conflict if the " +
			"retention window has passed and the state has been reaped — check `restorable-until` from " +
			"terrapod_deleted_workspace_list first. Also fails with a conflict if this deletion has ALREADY been " +
			"restored (see `restored-to`), because a second restore would put a second live workspace with the same " +
			"state lineage over the same infrastructure; only pass force if the earlier one is known to be gone. " +
			"Only the newest state versions are copied — anything beyond the server's cap is reported in " +
			"`state-versions-skipped` rather than dropped silently. Because a restore materialises state (and " +
			"therefore secrets) into a workspace the caller can read, confirm with the user before calling it.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in restoreIn) (*mcp.CallToolResult, *terrapod.RestoredWorkspace, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		w, err := c.RestoreDeletedWorkspace(ctx, in.WorkspaceID, terrapod.RestoreOptions{Name: in.Name, Force: in.Force})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, w, nil
	})

	// ── terrapod_oidc_grant_create / _update / _delete ───────────────
	//
	// MUTATING rather than destructive for create and update, DESTRUCTIVE for delete:
	// deleting withdraws a grant a live pipeline may be exchanging against right now,
	// where `enabled: false` is the reversible way to stop honouring one. The roles a
	// grant references are never touched by any of these -- the reference direction is
	// grant -> role -- so a delete cannot take a role away from anybody else.
	type oidcGrantCreateIn struct {
		Name        string            `json:"name" jsonschema:"unique handle for the grant, and the name a pipeline passes as the exchange request's grant attribute to assume it -- so it is a contract with whoever owns that pipeline, not merely a label, and it also lets an audit row name the grant rather than referencing a UUID"`
		Issuer      string            `json:"issuer" jsonschema:"the NAME of an issuer the Helm chart declares, never its URL -- read terrapod_oidc_trust_issuers for the valid names. The URL is the chart's to change, so a grant pinning it would silently stop matching after a legitimate issuer migration. An undeclared name is refused: declaring an issuer is an operator's act on api.config.oidc_trust.issuers and cannot be done through the API"`
		Conditions  map[string]string `json:"conditions" jsonschema:"claim equality conditions, ALL of which must hold, matched by EXACT EQUALITY -- never a pattern, so there is no value meaning any. A claim the presented token does not carry REFUSES. This is the inverse of login claim mapping, where an absent claim skips its rule and any one matching rule grants. AT LEAST ONE IS REQUIRED and an empty map is refused, because a grant with no conditions is trust every identity this issuer will mint. Name the claims that actually narrow the subject -- a repository id and a ref, not an organisation that every pipeline shares"`
		Roles       []string          `json:"roles" jsonschema:"exactly the roles the exchanged token carries -- the whole of what it reaches, never an addition to anything, because an exchanged token is detached and its bearer holds no other Terrapod identity to add to. At least one is required. ANY role may be named, admin included -- federating into an administrator role is how a pipeline provisions the platform it runs on. Be clear what that means: a pipeline holding admin can rewrite the very grant that conferred it, and no condition closes that loop. What bounds it is that only a platform admin may write a grant, and that the conditions decide which workload may assume it -- so condition an admin grant on a claim no other pipeline satisfies"`
		Description string            `json:"description,omitempty" jsonschema:"free-text note for whoever reads the grant later"`
		Enabled     *bool             `json:"enabled,omitempty" jsonschema:"omit for true. Set false to create a grant that is not yet honoured"`
		// SECONDS on both, as both prior arts express a duration. These are a FIELD
		// description apiece, so the catalogue golden freezes them -- unlike the
		// tool-level Description above it, which nothing pins.
		TokenTTLSeconds    *int64 `json:"token_ttl_seconds,omitempty" jsonschema:"DEFAULT lifetime in SECONDS of the token an exchange under this grant mints -- Vault calls this token_ttl. OMIT TO INHERIT ONE HOUR; the default is applied at the exchange rather than written into the grant, so a deployment that later shortens its own default moves every grant that inherits it. Bounded by token_max_ttl_seconds when that is set and by the deployment maximum either way: A GRANT MAY ONLY EVER SHORTEN A LIFETIME, NEVER EXTEND ONE, and a value above either ceiling is REFUSED with a message naming the field. Prefer the shortest lifetime the pipeline can finish in -- the whole value of an exchanged token over a long-lived one is how briefly it exists. OMIT IT, do not send 0: 0 is not a lifetime and is refused here. 0 means something different on terrapod_oidc_grant_update, where it CLEARS an already-set lifetime -- on a create there is nothing to clear"`
		TokenMaxTTLSeconds *int64 `json:"token_max_ttl_seconds,omitempty" jsonschema:"this grant's own CEILING in SECONDS on the lifetime of a token exchanged under it -- Vault's token_max_ttl, AWS's MaxSessionDuration. OMIT TO INHERIT the deployment's auth.service_token_max_ttl_hours; a value above that is REFUSED. Set this when the pipeline is allowed to ask the exchange for a duration of its own: a requested duration LONGER THAN THIS IS CLAMPED TO IT RATHER THAN REFUSED, deliberately, because the exchange answers every refusal with one indistinguishable message and refusing a long request would tell an unauthenticated caller what the ceiling is. The caller learns what it actually got from the response's expires-at, never the limit. OMIT IT rather than sending 0, which is refused here -- 0 clears on terrapod_oidc_grant_update, but a create has nothing to clear"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_grant_create",
		Description: "Create an inbound OIDC grant (#2782) — the thing a CI pipeline ASSUMES to exchange its own provider's " +
			"OIDC token for a short-lived Terrapod token carrying exactly the roles this grant names. Requires platform " +
			"admin, because a grant confers roles and so reaches whatever those roles reach. READ " +
			"terrapod_oidc_trust_issuers FIRST: `issuer` must be a name the chart declares, and an undeclared one is " +
			"refused rather than created inert. CONDITIONS ARE THE WHOLE CONTROL — they are ANDed and matched by exact " +
			"equality, so a grant is exactly as narrow as the claims it names, and naming only a claim every pipeline in " +
			"the organisation shares lets every one of them assume it. Prefer a repository id over a repository name, " +
			"because a name can be re-created by someone else. THE PIPELINE MUST NAME THIS GRANT at the exchange, as AWS " +
			"takes a RoleArn and Vault takes `role=`, so tell whoever owns it the `name` you chose here — naming it selects " +
			"among the grants that pipeline's token already satisfies and can never widen what it reaches, which is why " +
			"adding a grant cannot quietly broaden an existing pipeline. The refusals are deliberate and name their field: " +
			"no conditions, an empty condition value, no roles, an unknown role. `admin` is NOT refused and is a " +
			"deliberate, bounded choice -- see the roles field. HOW LONG THE TOKEN " +
			"LASTS is three tiers, all in SECONDS: `token_ttl_seconds` is the grant's default (omit for one hour), " +
			"`token_max_ttl_seconds` is the grant's own ceiling (omit to inherit the deployment maximum), and a pipeline " +
			"may ask the exchange for a shorter duration still. A grant can only ever SHORTEN what the deployment " +
			"allows — a value above either ceiling is refused, naming the field — so setting these can never widen " +
			"anything, and the shortest lifetime the pipeline can finish in is the right one.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in oidcGrantCreateIn) (*mcp.CallToolResult, *terrapod.OIDCGrant, error) {
		enabled := true
		if in.Enabled != nil {
			enabled = *in.Enabled
		}
		out, err := c.CreateOIDCGrant(ctx, terrapod.CreateOIDCGrantRequest{
			Name:        in.Name,
			Issuer:      in.Issuer,
			Conditions:  in.Conditions,
			Roles:       in.Roles,
			Description: in.Description,
			Enabled:     enabled,
			// Passed straight through. nil omits the attribute, which the server reads as
			// "inherit" -- never a zero, which the write boundary refuses outright.
			TokenTTLSeconds:    in.TokenTTLSeconds,
			TokenMaxTTLSeconds: in.TokenMaxTTLSeconds,
		})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, out, nil
	})

	type oidcGrantUpdateIn struct {
		ID          string             `json:"id" jsonschema:"the grant id, as terrapod_oidc_grants reports it"`
		Issuer      *string            `json:"issuer,omitempty" jsonschema:"omit to leave unchanged. An issuer the chart no longer declares is TOLERATED when left untouched -- so a grant whose issuer was withdrawn stays editable and can be repointed or disabled -- but supplying a new undeclared one is refused"`
		Conditions  *map[string]string `json:"conditions,omitempty" jsonschema:"omit to leave unchanged. REPLACES the whole set rather than merging, so send every condition that should hold, not just the new one. An empty map is refused here exactly as it is on create"`
		Roles       *[]string          `json:"roles,omitempty" jsonschema:"omit to leave unchanged. REPLACES the whole list rather than adding to it. Any role may be named, admin included; raising a grant to admin lets that pipeline rewrite this grant, so check its conditions are narrow enough first"`
		Description *string            `json:"description,omitempty" jsonschema:"omit to leave unchanged"`
		Enabled     *bool              `json:"enabled,omitempty" jsonschema:"omit to leave unchanged. FALSE is the reversible way to stop honouring a grant -- prefer it to deleting when it may be wanted again"`
		// On the update path these carry THREE states, so the schema has to name the
		// clear signal: omitted leaves the stored value alone and 0 clears it back to
		// inheriting. 0 is free to mean that because the write boundary refuses it as a
		// lifetime, so it can never collide with a real setting -- and the convention is
		// stated HERE, in a field description the catalogue golden freezes, rather than
		// being left for an agent to infer.
		TokenTTLSeconds    *int64 `json:"token_ttl_seconds,omitempty" jsonschema:"the grant's DEFAULT token lifetime in SECONDS (Vault's token_ttl). OMIT TO LEAVE UNCHANGED. SEND 0 TO CLEAR IT back to inheriting one hour -- 0 is not a storable lifetime, so it is unambiguous, and clearing is the only way to hand a grant back to the deployment default once it has named one. Any other value must be at or below this grant's token_max_ttl_seconds and the deployment maximum, or the update is REFUSED with a message naming the field. Narrowing applies to the NEXT exchange only: tokens already minted keep the lifetime they were issued with, so shortening this is not a revocation of what is outstanding"`
		TokenMaxTTLSeconds *int64 `json:"token_max_ttl_seconds,omitempty" jsonschema:"the grant's own CEILING in SECONDS on an exchanged token's lifetime (Vault's token_max_ttl, AWS's MaxSessionDuration). OMIT TO LEAVE UNCHANGED. SEND 0 TO CLEAR IT back to inheriting the deployment's auth.service_token_max_ttl_hours. A value above the deployment maximum is REFUSED; lowering it below the grant's current default is also refused, so send both together when tightening a grant. A duration a pipeline requests above this ceiling is CLAMPED to it rather than refused, because the exchange's refusals are one indistinguishable message by design"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_grant_update",
		Description: "Change an inbound OIDC grant (#2782). Requires platform admin. ONLY THE FIELDS SENT ARE CHANGED, and " +
			"`conditions` and `roles` REPLACE rather than merge — send the complete set, because sending one condition " +
			"where the grant had three WIDENS it to whatever the remaining one matches. `name` is not among the fields " +
			"this tool can change, and that matters: a pipeline names the grant it assumes, so the name is part of the " +
			"grant's contract with whoever calls the exchange. Narrowing takes effect on the next exchange; tokens already " +
			"minted keep the roles they were issued with until they expire, so narrowing a grant is not a revocation of " +
			"what is already outstanding. To stop honouring a grant entirely, set `enabled: false` rather than deleting " +
			"it: that is reversible and leaves the record in place. THE TWO LIFETIME FIELDS ARE IN SECONDS and take a " +
			"third value the others do not: omitting one leaves it alone, a number sets it, and 0 CLEARS it back to " +
			"inheriting — one hour for `token_ttl_seconds`, the deployment maximum for `token_max_ttl_seconds`. " +
			"Clearing is the only way to hand a grant back to the deployment default once it has named a lifetime of " +
			"its own. Shortening either one applies to the next exchange; tokens already minted keep what they were " +
			"issued with.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in oidcGrantUpdateIn) (*mcp.CallToolResult, *terrapod.OIDCGrant, error) {
		out, err := c.UpdateOIDCGrant(ctx, in.ID, terrapod.UpdateOIDCGrantRequest{
			Issuer:             in.Issuer,
			Conditions:         in.Conditions,
			Roles:              in.Roles,
			Description:        in.Description,
			Enabled:            in.Enabled,
			TokenTTLSeconds:    lifetimeUpdate(in.TokenTTLSeconds),
			TokenMaxTTLSeconds: lifetimeUpdate(in.TokenMaxTTLSeconds),
		})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, out, nil
	})

	type oidcGrantDeleteIn struct {
		ID string `json:"id" jsonschema:"the grant id, as terrapod_oidc_grants reports it"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_grant_delete",
		Description: "Delete an inbound OIDC grant (#2782), withdrawing it. Requires platform admin. CONFIRM WITH THE USER " +
			"FIRST: a pipeline may be assuming this grant right now, and its next exchange will be refused with a message " +
			"that says only that the token was not accepted — the refusals are deliberately indistinguishable to a caller, " +
			"so whoever owns that pipeline cannot tell from the error that a grant was removed. PREFER " +
			"terrapod_oidc_grant_update WITH `enabled: false`, which stops the grant being honoured, is reversible, and " +
			"leaves the record for whoever asks later why the pipeline broke. The roles this grant referenced are NOT " +
			"touched: the reference direction is grant to role, so nothing else loses access. Tokens already exchanged " +
			"keep working until they expire; this stops new ones.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in oidcGrantDeleteIn) (*mcp.CallToolResult, *struct{}, error) {
		if err := c.DeleteOIDCGrant(ctx, in.ID); err != nil {
			return errResult(err), nil, nil
		}
		return nil, &struct{}{}, nil
	})

	// ── terrapod_oidc_signing_key_rotate ─────────────────────────────
	//
	// Destructive rather than merely mutating: it retires the key every
	// federation target has already fetched, and it is the whole deployment's
	// trust root, not one workspace's setting. Nothing is destroyed in the
	// infrastructure sense, so the blast radius is the reason — a mishandled
	// rotation stops every federated run authenticating at once, which is
	// exactly the class of call a host must put in front of a human.
	type oidcRotateIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_signing_key_rotate",
		Description: "Add a new OIDC signing key for run identity tokens and retire the one currently signing (#1901). " +
			"Requires platform admin. CONFIRM WITH THE USER FIRST: this replaces the signing half of a published trust " +
			"root for EVERY federated workspace at once, and getting the timing wrong stops every federated run " +
			"authenticating to its cloud or secret store. Read terrapod_oidc_signing_keys first — a rotation is only " +
			"safe to judge against which key is signing now. A rotation is a SET, not a swap: the new key is published " +
			"immediately and begins signing only after the deployment's propagation window, so the returned key's " +
			"`signing` is FALSE and that is correct, not a failure. Report `note` verbatim rather than restating " +
			"the window — its length is the operator's configuration and only the server knows the value. The retired " +
			"key stays published for its grace window because the tokens it already signed are still inside their own " +
			"lifetime, so do NOT rotate again to 'finish' the first one: that retires the key that has only just " +
			"started signing and is the way to break federation with two individually-correct calls. Fails with a " +
			"conflict when the deployment signs with an operator-supplied key — there is nothing for Terrapod to " +
			"rotate, and replacing it is the operator's own key management, not something to retry.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ oidcRotateIn) (*mcp.CallToolResult, *terrapod.OIDCSigningKeyRotation, error) {
		rot, err := c.RotateOIDCSigningKey(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, rot, nil
	})
}
