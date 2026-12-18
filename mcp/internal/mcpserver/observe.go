package mcpserver

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// registerObserve adds the read-rich "Observe" tools — the surface a
// state-owning platform has that a CRUD-first MCP does not: reason about and
// diagnose the estate (workspaces, runs, plan JSON, …) before acting.
func registerObserve(s *mcp.Server, c *terrapod.Client) {
	// ── terrapod_workspace_list ──────────────────────────────────────
	type workspaceListIn struct {
		PageSize int    `json:"page_size,omitempty" jsonschema:"max workspaces to return in this page (default 50)"`
		Search   string `json:"search,omitempty" jsonschema:"filter workspaces by name substring"`
		Engine   string `json:"engine,omitempty" jsonschema:"return only workspaces on this execution engine: terraform or pulumi. Omit for every engine. Narrow with this before doing anything that assumes one engine — the tools differ by engine"`
	}
	// Mapped rather than embedding `terrapod.WorkspaceLatestRun` directly: the
	// SDK's tags are the API's JSON:API kebab-case, and everything an MCP tool
	// returns is snake_case. Embedding it produced one object that switched
	// convention half way down -- `execution_mode` beside `run-kind` -- which an
	// agent has to notice rather than read.
	type runActionsSummary struct {
		IsConfirmable bool `json:"is_confirmable"`
		IsDiscardable bool `json:"is_discardable"`
		IsCancelable  bool `json:"is_cancelable"`
		IsRetryable   bool `json:"is_retryable"`
	}
	type latestRunSummary struct {
		ID       string `json:"id"`
		Status   string `json:"status"`
		PlanOnly bool   `json:"plan_only"`
		// RFC3339.
		CreatedAt string `json:"created_at,omitempty"`
		// `plan_apply`, `configure` or `full`.
		RunKind string `json:"run_kind,omitempty"`
		// Neither `run_kind` nor `plan_only` can say it: a destroy reports
		// `plan_apply`, and applying one needs `run:apply-destroy`.
		IsDestroy bool `json:"is_destroy"`
		// Keyed `planning_at`, `applying_at`, `configuring_at`; a phase that has
		// not started is absent rather than empty.
		PhaseStartedAt map[string]string `json:"phase_started_at,omitempty"`
		Actions        runActionsSummary `json:"actions"`
	}

	summariseRun := func(r *terrapod.WorkspaceLatestRun) *latestRunSummary {
		if r == nil {
			return nil
		}
		phases := map[string]string{}
		for k, v := range r.PhaseStartedAt {
			phases[strings.ReplaceAll(k, "-", "_")] = v
		}
		if len(phases) == 0 {
			phases = nil
		}
		return &latestRunSummary{
			ID: r.ID, Status: r.Status, PlanOnly: r.PlanOnly, CreatedAt: r.CreatedAt,
			RunKind: r.RunKind, IsDestroy: r.IsDestroy, PhaseStartedAt: phases,
			Actions: runActionsSummary{
				IsConfirmable: r.Actions.IsConfirmable,
				IsDiscardable: r.Actions.IsDiscardable,
				IsCancelable:  r.Actions.IsCancelable,
				IsRetryable:   r.Actions.IsRetryable,
			},
		}
	}

	type workspaceSummary struct {
		ID            string `json:"id"`
		Name          string `json:"name"`
		Engine        string `json:"engine,omitempty"`
		ExecutionMode string `json:"execution_mode"`
		// Which operations the workspace has (#1966). In the summary for the
		// same reason `engine` is: both decide which tools answer for this
		// workspace at all, so an agent that has to `get` each one to find
		// out is being made to pay per workspace for an orientation read.
		// NEITHER carries `omitempty` -- a false is the informative value
		// here (plan/apply off is the whole point of a configure-only
		// workspace) and dropping it would read as "not applicable".
		PlanApplyEnabled bool              `json:"plan_apply_enabled"`
		ConfigureEnabled bool              `json:"configure_enabled"`
		Locked           bool              `json:"locked"`
		LockReason       string            `json:"lock_reason,omitempty"`
		LockedBy         string            `json:"locked_by,omitempty"`
		DriftStatus      string            `json:"drift_status,omitempty"`
		Labels           map[string]string `json:"labels,omitempty"`
		// The newest run, for the same reason the two operation booleans are
		// here: without it an agent orienting itself -- which workspaces have a
		// run it can act on, which are mid-plan, which last errored -- has to
		// `get` every workspace to find out, paying per workspace for a
		// question about the fleet (#2630). It carries the run document's own
		// `actions`, so the answer needs no second call either.
		//
		// `omitempty` on the pointer: a workspace that has never run has no
		// latest run, and an empty object would read as one with every field
		// at its zero value -- a `status` of "" and every action false, which
		// is a different and wrong claim.
		LatestRun *latestRunSummary `json:"latest_run,omitempty"`
	}
	type workspaceListOut struct {
		// Returned is how many workspaces this response contains; Total is the
		// full count on the instance (post-filter). Returned < Total means the
		// result is a truncated page — narrow with `search` or raise page_size.
		Returned   int                `json:"returned"`
		Total      int                `json:"total"`
		Truncated  bool               `json:"truncated"`
		Workspaces []workspaceSummary `json:"workspaces"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_workspace_list",
		Description: "List workspaces on this Terrapod instance with their engine, declared operations, status, execution mode, lock state, drift status, and labels. Use this to orient before acting. Each workspace reports its `engine` — `terraform` (OpenTofu/Terraform) or `pulumi` — and several tools answer for one engine only, so read it before choosing one; `engine` also narrows the list server-side. Each also reports which OPERATIONS it has as two independent booleans: `plan_apply_enabled` (the terraform/tofu/pulumi lifecycle) and `configure_enabled` (the ansible configure operation). Read them for the same reason as `engine`: they decide which tools apply, so queueing a plan on a workspace with `plan_apply_enabled` false, or reaching for the inventory tools where `configure_enabled` is false, is a refusal you can see coming. A workspace may have both; it can never have neither. Each workspace also reports its newest run as `latest_run` -- status, kind, whether it is a destroy, when each phase started, and the run document's own `actions` block saying what is offered on it right now -- so you can see which workspaces have something to act on without reading each one in turn. It is absent on a workspace that has never run, which is not the same as a run with no actions. Returns up to page_size workspaces; `total` reports the full count so you know if the result was truncated (narrow with `search` or `engine`).",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceListIn) (*mcp.CallToolResult, workspaceListOut, error) {
		size := in.PageSize
		if size <= 0 {
			size = 50
		}
		list, err := c.ListWorkspaces(ctx, terrapod.WorkspaceListOptions{PageSize: size, Search: in.Search, Engine: in.Engine})
		if err != nil {
			return errResult(err), workspaceListOut{}, nil
		}
		// Total comes from the server's meta.pagination (see #862); it is the
		// authoritative count, not the length of this page. max() guards a
		// server that predates pagination and returns no meta (TotalCount 0).
		total := max(list.TotalCount, len(list.Items))
		out := workspaceListOut{
			Returned:  len(list.Items),
			Total:     total,
			Truncated: len(list.Items) < total,
		}
		for i := range list.Items {
			w := &list.Items[i]
			out.Workspaces = append(out.Workspaces, workspaceSummary{
				ID: w.ID, Name: w.Name, Engine: w.Engine, ExecutionMode: w.ExecutionMode,
				PlanApplyEnabled: w.PlanApplyEnabled, ConfigureEnabled: w.ConfigureEnabled,
				Locked: w.Locked, LockReason: w.LockReason, LockedBy: w.LockedBy, DriftStatus: w.DriftStatus, Labels: w.Labels,
				LatestRun: summariseRun(w.LatestRun),
			})
		}
		return nil, out, nil
	})

	// ── terrapod_workspace_get ───────────────────────────────────────
	type workspaceGetIn struct {
		Workspace string `json:"workspace" jsonschema:"the workspace id (ws-...) or its name"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_workspace_get",
		Description: "Get one workspace's full configuration and status by id (ws-...) or name — execution mode/backend, VCS wiring, labels, drift, lock, resource sizing. Which OPERATIONS it has are two independent booleans: `plan-apply-enabled` (the terraform/tofu/pulumi lifecycle) and `configure-enabled` (the ansible configure operation). A workspace may have both and can never have neither, so read them before choosing a tool. `config-directory` is only WHERE a configure operation runs, never whether there is one: it is an ordinary path whose empty value means the configuration version's root, so an empty `config-directory` on a workspace with `configure-enabled` true is rooted at the top of the repository and not misconfigured. One field is not what it looks like: `oidc-audiences` is returned as the MERGED view of the deployment's cloud identity catalogue with this workspace's own override, so an entry appearing here does NOT mean the workspace set it. Writing this value back through terrapod_workspace_update would promote every inherited entry into a permanent override. Read terrapod_oidc_audience_defaults and subtract it to get what the workspace actually owns.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceGetIn) (*mcp.CallToolResult, *terrapod.Workspace, error) {
		if in.Workspace == "" {
			return errText("workspace id or name is required"), nil, nil
		}
		var (
			w   *terrapod.Workspace
			err error
		)
		if strings.HasPrefix(in.Workspace, "ws-") {
			w, err = c.GetWorkspace(ctx, in.Workspace)
		} else {
			w, err = c.GetWorkspaceByName(ctx, in.Workspace)
		}
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, w, nil
	})

	// ── terrapod_run_queue ───────────────────────────────────────────
	type runQueueIn struct {
		PageSize int `json:"page_size,omitempty" jsonschema:"max queued runs to return (default: the whole queue)"`
	}
	type queuedRunOut struct {
		ID              string `json:"id"`
		WorkspaceID     string `json:"workspace_id"`
		Status          string `json:"status"`
		PositionInQueue int    `json:"position_in_queue"`
	}
	type runQueueOut struct {
		// Count is how many of the queue THIS caller can see; Pending and
		// Running describe the whole deployment, which is what makes
		// `position - running` the number of runs ahead of one of yours.
		Count   int            `json:"count"`
		Pending int            `json:"pending"`
		Running int            `json:"running"`
		Queue   []queuedRunOut `json:"queue"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_queue",
		Description: "Why a run has not started yet: the deployment's run queue, oldest first, with each run's POSITION, plus how many runs are pending and running overall. " +
			"This is the answer to 'my run is queued, how long' — `position_in_queue` minus `running` is how many runs are ahead of it. A run sitting at position 1 with `running` already at the deployment's capacity is waiting for a slot; a run with no position at all is not queued, and terrapod_run_get will say which phase it is in instead. " +
			"Oldest first, the opposite of terrapod_run_list, because a queue is served in the order it was joined: position 1 has been waiting longest. " +
			"Which runs are LISTED is filtered by your read access on each run's workspace, and the POSITIONS are not — a position counted over your visible slice would understate the wait it reports, so a run of yours at position 9 may show only three runs ahead of it that you can see. `pending` and `running` are deployment-wide for the same reason; they are two integers about load and carry no identity. " +
			"Terraform/OpenTofu runs only: the queue is the one the `terraform`/`tofu` cloud backend reads, and both doors onto it share one population so a run has one position rather than a different one per surface. A Pulumi or Ansible run that is waiting will not appear here.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runQueueIn) (*mcp.CallToolResult, runQueueOut, error) {
		queued, err := c.ListRunQueue(ctx, 0, in.PageSize)
		if err != nil {
			return errResult(err), runQueueOut{}, nil
		}
		capacity, err := c.GetRunCapacity(ctx)
		if err != nil {
			return errResult(err), runQueueOut{}, nil
		}
		// Empty slice rather than nil: an empty queue is a real and useful
		// answer -- "nothing is waiting, so the wait is not the reason" -- and
		// `null` fails the derived output schema.
		out := runQueueOut{
			Count:   len(queued),
			Pending: capacity.Pending,
			Running: capacity.Running,
			Queue:   make([]queuedRunOut, 0, len(queued)),
		}
		for _, q := range queued {
			out.Queue = append(out.Queue, queuedRunOut{
				ID:              q.ID,
				WorkspaceID:     q.WorkspaceID,
				Status:          q.Status,
				PositionInQueue: q.PositionInQueue,
			})
		}
		return nil, out, nil
	})

	// ── terrapod_run_list ────────────────────────────────────────────
	type runListIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) whose runs to list"`
		PageSize    int    `json:"page_size,omitempty" jsonschema:"max runs to return (default 20, newest first)"`
	}
	type runSummary struct {
		ID     string `json:"id"`
		Status string `json:"status"`
		// Which engine produced this run. A run inherits its workspace's
		// engine, and several tools answer for one engine only: the plan JSON
		// is OpenTofu/Terraform's document, and a Pulumi run carries neither an
		// IaC security scan nor an AI policy verdict (it IS cost-estimated, and
		// it DOES evaluate OPA policy sets). So an agent reading a run needs to
		// know which engine it is looking at before reaching for the next tool.
		Engine string `json:"engine,omitempty"`
		// What the run IS, in one word (#2507): `plan_apply`, `configure` (an
		// ansible configure and nothing else) or `full` (an apply followed by
		// a configure). Without it an agent listing runs has to derive the
		// kind from flags this summary does not even carry -- `is_configure`
		// is not here -- and the UI's own derivation of exactly that is what
		// labelled a configure-only run "plan + apply" AND "configure" at
		// once. Whether a run is speculative stays `plan_only` below.
		RunKind  string `json:"run_kind,omitempty"`
		PlanOnly bool   `json:"plan_only"`
		// A saved plan (#1903) sitting at `planned` looks exactly like a run
		// awaiting a human, and is not: its apply is deferred, so it holds
		// nothing and the workspace is free. Without this an agent reports a
		// workspace as blocked when it is not.
		SavePlan   bool   `json:"save_plan,omitempty"`
		IsDestroy  bool   `json:"is_destroy"`
		HasChanges *bool  `json:"has_changes,omitempty"`
		Source     string `json:"source,omitempty"`
		CreatedAt  string `json:"created_at,omitempty"`
		// Which agent pool actually ran it (#1231) — on a multi-pool
		// workspace this is the only place the answer is visible.
		AgentPoolID string `json:"agent_pool_id,omitempty"`
		// Conditional auto-apply (#1274/#1301). A run held back by its mode
		// sits at `planned` looking exactly like one awaiting a human — the
		// reason is the only thing that distinguishes them, and held runs are
		// the interesting case when listing. Without these an agent has to
		// fetch every run individually to find out which need attention.
		AutoApplyMode           string `json:"auto_apply_mode,omitempty"`
		AutoApplyDeclinedReason string `json:"auto_apply_declined_reason,omitempty"`
	}
	type runListOut struct {
		Count int          `json:"count"`
		Runs  []runSummary `json:"runs"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_list",
		Description: "List recent runs for a workspace (newest first) with the engine that produced each, status, `run_kind` -- which says in one word what each run IS: `plan_apply`, `configure` (an ansible configure and nothing else) or `full` (an apply followed by a configure) -- whether each is plan-only/destroy or a deferred saved plan, whether the plan had changes, and — for conditional auto-apply — the run's mode and why it was held. A run with save_plan=true at `planned` is NOT holding the workspace: its apply was deferred by `terraform plan -out=FILE` and begins only when someone applies that file. A run showing auto_apply_declined_reason reached `planned` and stopped because its plan contained something its mode does not auto-apply (a destroy or replace, or an in-place update under `create`); it is waiting for a human to confirm or discard.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runListIn) (*mcp.CallToolResult, runListOut, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), runListOut{}, nil
		}
		size := in.PageSize
		if size <= 0 {
			size = 20
		}
		runs, err := c.ListWorkspaceRuns(ctx, in.WorkspaceID, 1, size)
		if err != nil {
			return errResult(err), runListOut{}, nil
		}
		out := runListOut{Count: len(runs)}
		for i := range runs {
			r := &runs[i]
			out.Runs = append(out.Runs, runSummary{
				ID: r.ID, Status: r.Status, Engine: r.Engine,
				RunKind:  r.RunKind,
				PlanOnly: r.PlanOnly, SavePlan: r.SavePlan,
				IsDestroy:  r.IsDestroy,
				HasChanges: r.HasChanges, Source: r.Source, CreatedAt: r.CreatedAt,
				AgentPoolID:             r.AgentPoolID,
				AutoApplyMode:           r.AutoApplyMode,
				AutoApplyDeclinedReason: r.AutoApplyDeclinedReason,
			})
		}
		return nil, out, nil
	})

	// ── terrapod_run_get ─────────────────────────────────────────────
	type runGetIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid)"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_get",
		Description: "Get one run's full status incl. Terrapod-native detail: `run-kind`, which says in one word what the run IS -- `plan_apply`, `configure` (an ansible configure and nothing else) or `full` (an apply followed by a configure, one run driven as two Jobs) -- so you need not derive it from is-configure and configure-after-apply; whether it is speculative stays `plan-only`. Also: has-changes, drift flag, error message, the resource profile -- `peak-memory-bytes` and `runner-exit-*` are whichever phase reported LAST, so on a run that applies AND configures they describe the configure; read `phase-profiles` for a given phase's own figures -- which agent pool executed it (and which pools could have), `run-variable-keys` naming the variables this run overrode with `-var` or `-var-file` (the KEYS only -- the values are never echoed, because nothing records which of them were secrets), and which lifecycle actions (apply/discard/cancel) are currently permitted.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runGetIn) (*mcp.CallToolResult, *terrapod.Run, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		r, err := c.GetRun(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, r, nil
	})

	// ── terrapod_run_plan_json ───────────────────────────────────────
	type planJSONIn struct {
		RunID    string   `json:"run_id" jsonschema:"the run id whose structured JSON plan output to fetch"`
		View     string   `json:"view,omitempty" jsonschema:"changes (default): the resources the plan acts on, each with only the attributes that change — OpenTofu/Terraform runs only. full: the raw plan document, which also reads a Pulumi run's preview digest"`
		Address  string   `json:"address,omitempty" jsonschema:"changes view: keep resources whose address starts with this, or matches it as a glob when it contains * or ? (brackets are literal, as in an index like web[0])"`
		Actions  []string `json:"actions,omitempty" jsonschema:"changes view: keep resources with any of these actions: create, update, delete, replace, read, no-op. Default is every action except no-op"`
		Start    int      `json:"start,omitempty" jsonschema:"changes view: index of the first change to return, for paging"`
		Limit    int      `json:"limit,omitempty" jsonschema:"changes view: max changes to return (default 100)"`
		Offset   int64    `json:"offset,omitempty" jsonschema:"full view: byte offset to read the document from, for paging"`
		MaxBytes int64    `json:"max_bytes,omitempty" jsonschema:"full view: cap on returned bytes (default 65536)"`
	}
	type planJSONOut struct {
		RunID            string      `json:"run_id"`
		View             string      `json:"view"`
		TerraformVersion string      `json:"terraform_version,omitempty"`
		Errored          bool        `json:"errored,omitempty"`
		Summary          planSummary `json:"summary"`
		// TotalBytes is the size of the whole document, whichever view.
		TotalBytes int64 `json:"total_bytes"`
		Truncated  bool  `json:"truncated"`

		// changes view. Matched is how many changes passed the filters; it is
		// a pointer so that "none matched" (0) is distinct from the full view,
		// where it does not apply.
		Matched *int         `json:"matched,omitempty"`
		Start   int          `json:"start,omitempty"`
		Changes []planChange `json:"changes,omitempty"`

		// full view: the parsed document when it fits in max_bytes, otherwise a
		// chunk of its text starting at Offset.
		PlanJSON     map[string]any `json:"plan_json,omitempty"`
		PlanJSONText string         `json:"plan_json_text,omitempty"`
		Offset       int64          `json:"offset,omitempty"`
		NextOffset   int64          `json:"next_offset,omitempty"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_plan_json",
		Description: "Fetch what a run's plan will do, from its structured JSON plan. " +
			"OpenTofu/Terraform ONLY: the document is `tofu show -json`, and a Pulumi run writes a preview digest of a different shape — view=changes refuses it (view=full reads the digest) rather than reporting the no-changes it would otherwise parse to. " +
			"The default view=changes is compact, usually a few KB: tofu's add/change/destroy counts, then each resource the plan acts on with only the attributes that change (before and after), sensitive values redacted and values not known until apply marked as such. " +
			"Narrow it with `address` (a prefix, or a glob) and `actions`; `matched` and `truncated` say whether there is more, and `start`/`limit` page through it. " +
			"view=full returns the whole document: as the parsed `plan_json` object when it fits in max_bytes, otherwise as a `plan_json_text` chunk to page through with `offset` (pass back `next_offset`). A full plan is often megabytes. Sensitive values are redacted in both views. " +
			"An error saying no JSON plan is available means the run has not finished planning, or produced none; terrapod_run_logs has the text plan. " +
			"Needs the state:read capability on the workspace (the plan tier, the same as downloading raw state) — the document carries resolved values, so a read-only principal is refused.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in planJSONIn) (*mcp.CallToolResult, planJSONOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), planJSONOut{}, nil
		}
		view := in.View
		if view == "" {
			view = "changes"
		}
		if view != "changes" && view != "full" {
			return errText("view must be 'changes' or 'full'"), planJSONOut{}, nil
		}
		filter := planFilter{Address: in.Address, Actions: in.Actions}
		if err := filter.validate(); err != nil {
			return errText(err.Error()), planJSONOut{}, nil
		}

		raw, err := c.GetRunPlanJSON(ctx, in.RunID)
		if err != nil {
			if terrapod.IsNotFound(err) {
				return errText("no JSON plan is available for run " + in.RunID +
					": it has not finished planning, or it produced none. terrapod_run_logs shows the text plan."), planJSONOut{}, nil
			}
			return errResult(err), planJSONOut{}, nil
		}
		// A Pulumi preview writes a digest into this slot, not a Terraform plan
		// (#1572). It shares no field with `tofu show -json`, so it unmarshals
		// cleanly into tfPlan and yields nothing — the compact view reported
		// "0 to add, 0 to change, 0 to destroy" for a preview creating any
		// number of resources. Refuse the question rather than answer it wrongly,
		// and name the view that does have the answer.
		if engine := planDocumentEngine(raw); view == "changes" && engine != "" && engine != "terraform" {
			return errText(fmt.Sprintf(
				"run %s was produced by the %s engine, which writes a preview digest "+
					"rather than a Terraform plan. This view reads `tofu show -json` and "+
					"would report no changes for it. Use view=\"full\" to read the digest "+
					"(its change_summary and steps), or terrapod_run_logs for the preview "+
					"as a person sees it.", in.RunID, engine)), planJSONOut{}, nil
		}

		plan, err := parsePlan(raw)
		if err != nil {
			// Never echo the body: it can be megabytes.
			return errText(fmt.Sprintf("the run's JSON plan (%d bytes) could not be parsed: %v", len(raw), err)), planJSONOut{}, nil
		}

		// Redact the WHOLE document once, up front, and treat the result as
		// the document from here on -- including for `total_bytes` and for
		// paging. Redacting each chunk as it is served would be wrong twice
		// over: a secret straddling a chunk boundary would survive, and the
		// offsets an agent pages with would not match the bytes it was given.
		if secrets := planSecrets(plan); len(secrets) > 0 {
			var doc any
			dec := json.NewDecoder(bytes.NewReader(raw))
			dec.UseNumber()
			if err := dec.Decode(&doc); err == nil {
				if b, err := json.Marshal(redactDocument(doc, secrets)); err == nil {
					raw = b
				}
			}
		}

		total := int64(len(raw))
		out := planJSONOut{
			RunID:            in.RunID,
			View:             view,
			TerraformVersion: plan.TerraformVersion,
			Errored:          plan.Errored,
			Summary:          summarise(plan),
			TotalBytes:       total,
		}

		if view == "changes" {
			changes := compactChanges(plan, filter)
			matched := len(changes)
			limit := in.Limit
			if limit <= 0 {
				limit = 100
			}
			start := min(max(in.Start, 0), matched)
			end := min(start+limit, matched)
			out.Matched = &matched
			out.Start = start
			out.Changes = changes[start:end]
			out.Truncated = end < matched
			return nil, out, nil
		}

		maxBytes := in.MaxBytes
		if maxBytes <= 0 {
			maxBytes = 65536
		}
		off := min(max(in.Offset, 0), total)
		if off == 0 && total <= maxBytes {
			// UseNumber here too: this is the path that returns the parsed
			// object, and a plain decode would hand back numbers that differ
			// from the plan's own (see TestPlanJSONFullViewPreservesLargeNumbers).
			var doc map[string]any
			dec := json.NewDecoder(bytes.NewReader(raw))
			dec.UseNumber()
			if err := dec.Decode(&doc); err != nil {
				return errText(fmt.Sprintf("the run's JSON plan (%d bytes) could not be parsed: %v", total, err)), planJSONOut{}, nil
			}
			out.PlanJSON = doc
			return nil, out, nil
		}
		end := min(off+maxBytes, total)
		out.PlanJSONText = string(raw[off:end])
		out.Offset = off
		out.Truncated = end < total
		if out.Truncated {
			out.NextOffset = end
		}
		return nil, out, nil
	})

	// ── terrapod_run_logs ────────────────────────────────────────────
	type runLogsIn struct {
		RunID    string `json:"run_id" jsonschema:"the run id (run-...) whose log to fetch"`
		Phase    string `json:"phase,omitempty" jsonschema:"which phase to read: plan (default), apply, or configure for an Ansible run"`
		Offset   int64  `json:"offset,omitempty" jsonschema:"byte offset to read from; omit to get the END of the log, which is where a failure is"`
		MaxBytes int64  `json:"max_bytes,omitempty" jsonschema:"cap on returned bytes (default 16384)"`
	}
	type runLogsOut struct {
		RunID     string `json:"run_id"`
		Phase     string `json:"phase"`
		Log       string `json:"log"`
		Offset    int64  `json:"offset"`
		Bytes     int64  `json:"bytes"`
		Truncated bool   `json:"truncated"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_logs",
		Description: "Fetch a run's plan, apply or configure LOG — the engine's own output (OpenTofu/Terraform, or Pulumi), or ansible's for a configure, which is where the reason for a failure actually is. terrapod_run_get reports THAT a run errored and its exit code; this reports WHY. " +
			"Returns the END of the log by default, because that is where an error is reported and a full apply log can be megabytes; `truncated` says whether earlier output was dropped and `offset` says where the returned chunk starts, so pass that offset back to page further in. ANSI colour codes are stripped. " +
			"An empty log is not an error: a run that has not reached the phase yet simply has nothing to show. " +
			"A SECOND reason for `truncated` that is not paging: when the runner never stored the log at all -- a Job killed before it could upload, or a token that expired mid-run -- the API serves the live tail instead, and says so in a `[terrapod]` line at the very START of the body. Reading from the end means that line is usually outside the window, so a `truncated: true` there is NOT 'ask for an earlier page': the earlier output does not exist. Pass `offset: 0` to see whether that notice is present before concluding anything from a short log. " +
			"For `configure`, prefer terrapod_run_host_results first: ansible's output is per host and interleaved, so the per-host table says WHICH hosts failed far faster than reading the log, and this log then says why.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runLogsIn) (*mcp.CallToolResult, runLogsOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), runLogsOut{}, nil
		}
		phase := in.Phase
		if phase == "" {
			phase = "plan"
		}
		if phase != "plan" && phase != "apply" && phase != "configure" {
			return errText("phase must be 'plan', 'apply' or 'configure'"), runLogsOut{}, nil
		}

		// `Plain` on every phase, which for a configure also strips the per-host
		// line prefix the raw log carries (#2144) -- so an agent reads ansible's
		// own words rather than our framing, with no parsing of its own.
		opts := &terrapod.LogOptions{Plain: true, Offset: in.Offset}
		get := c.GetPlanLog
		switch phase {
		case "apply":
			get = c.GetApplyLog
		case "configure":
			get = c.GetConfigureLog
		}
		raw, err := get(ctx, in.RunID, opts)
		if err != nil {
			return errResult(err), runLogsOut{}, nil
		}

		max := in.MaxBytes
		if max <= 0 {
			max = 16384
		}
		out := runLogsOut{RunID: in.RunID, Phase: phase, Offset: in.Offset}
		if int64(len(raw)) > max {
			out.Truncated = true
			if in.Offset > 0 {
				// An explicit offset means the caller is paging forward, so
				// keep the FRONT of their window; tailing it would silently
				// skip the very bytes they asked for.
				raw = raw[:max]
			} else {
				// No offset: keep the END. A failure is reported last, so the
				// tail is the part worth spending context on.
				start := int64(len(raw)) - max
				// Advance to a line boundary. A byte-sized tail lands mid-line,
				// and the severed fragment reads as corrupt output rather than
				// as a truncation — noise a reader has to reason past. Only
				// when a newline is actually in range.
				if nl := bytes.IndexByte(raw[start:], '\n'); nl >= 0 && nl < len(raw[start:])-1 {
					start += int64(nl) + 1
				}
				out.Offset = start
				raw = raw[start:]
			}
		}
		out.Log = string(raw)
		out.Bytes = int64(len(raw))
		return nil, out, nil
	})

	// ── terrapod_workspace_cost ──────────────────────────────────────
	type wsCostIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) whose current managed-infrastructure monthly cost to estimate"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_workspace_cost",
		Description: "Estimate the CURRENT monthly cost of a workspace's managed infrastructure from its latest state (native cost engine — data only, no AI). Returns currency, the total monthly range, per-resource costs, the unpriced resources, and which state version was priced. `state-version` is null when the workspace has no state yet.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in wsCostIn) (*mcp.CallToolResult, *terrapod.WorkspaceCostEstimate, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		e, err := c.GetWorkspaceCostEstimate(ctx, in.WorkspaceID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, e, nil
	})

	// ── terrapod_ha_status ───────────────────────────────────────────
	type haStatusIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_ha_status",
		Description: "Report this Terrapod deployment's HA posture — both halves of it. (1) THE PAIR, the question to answer BEFORE a failover: on a FOLLOWER read `in-sync`, `seconds-since-last-sync` and `backfilling-classes` — a node mid-backfill is NOT in sync however recent its last sync, so treat a non-empty `backfilling-classes` as not-ready regardless of the timestamp; on a LEADER compare `oldest-event-age-seconds` against `retention-seconds`, since as they converge the follower is close to falling off the retained event window. `peer-configured` false means an ordinary single node and none of the pair fields apply. There is deliberately no 'N events behind' — seconds since the last SUCCESSFUL pull is the honest number, because a pull that returned nothing means caught up as of then. (2) IN-CLUSTER REDUNDANCY, which applies even with no peer: `components` gives ready-vs-desired per component and `single-replica-components` names those on exactly one ready replica — a deployment serving from one API pod is not highly available however well it replicates. If `components-unavailable-reason` is set the API could not read its namespace (usually a declined RBAC Role): that is UNKNOWN, not an outage, so never report an empty `components` as components being down. `ha-findings` lists SPECIFIC gaps and is the actionable part: `no-pdb` (a node drain can evict every replica at once), `pdb-blocks-eviction` (a PodDisruptionBudget that permits NO voluntary eviction — looks protective, actually stalls node drains), `node-concentration` and `zone-concentration`. Findings are raised ONLY where the cluster could have done better: a single-node k3s/kind cluster and a single-AZ deployment produce none, because neither could have spread. An EMPTY `ha-findings` therefore means 'nothing avoidable was found', not 'not checked'. `schedulable-nodes`/`cluster-zones` null means node reads were declined (opt-in, cluster-scoped) — placement is still reported but never judged. Even with everything visible this reports specific findings, never an overall verdict: PodDisruptionBudget coverage is checked, but anti-affinity and topology-spread configuration are not observable from a pod list, so do not claim HA is correctly configured.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ haStatusIn) (*mcp.CallToolResult, *terrapod.HAStatus, error) {
		st, err := c.GetHAStatus(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, st, nil
	})

	// ── terrapod_oidc_signing_keys ───────────────────────────────────
	type oidcSigningKeysIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_oidc_signing_keys",
		Description: "Report the OIDC signing keys Terrapod publishes as an identity provider for run identity tokens (#1901) -- the first thing to read when a federated run cannot authenticate to a cloud or secret store. Public key material only; the private half never leaves the API. Per key: `kid` (an RFC 7638 thumbprint, so it is the same value the federation target reads out of a token header and matches against the published JWKS), `created-at`, `activates-at`, `retired-at`, and `signing`. `signing-kid` names the key signing right now, and is EMPTY when nothing is -- the issuer is off, or every key's activation window is still ahead of it, which is not the same as an error. Read `signing` per key rather than inferring it from the timestamps: a rotation is a SET, not a swap, so the newest key is published immediately and starts signing only after the propagation window, because a federation target caches the JWKS on its own schedule and cannot verify a token signed with a key it has not fetched. A retired key stays published for its grace window, because the tokens it already signed are still inside their own lifetime. So the diagnosis for a rejected token is usually one of: no key is signing; the signing key is newer than the target's cached JWKS; or the workspace mints nothing for the provider configuration the run uses. Read that last one from the workspace's `oidc-audiences`, not from here: it is a MAP keyed on the provider configuration (`aws`, or `aws.west` for one aliased configuration), and it is the MERGED view of the deployment's catalogue with the workspace's own override, so an entry being present does not mean the workspace set it. A run mints only for the keys that map answers, so the question is whether the provider the configuration actually uses has one -- not whether the map is non-empty. Read-only; requires platform admin. Rotation is `terrapod_oidc_signing_key_rotate`, which is destructive and platform-admin gated: read this first, because a rotation is only safe to judge against which key is signing now and how recently the targets can have fetched the JWKS.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ oidcSigningKeysIn) (*mcp.CallToolResult, *terrapod.OIDCSigningKeySet, error) {
		set, err := c.ListOIDCSigningKeys(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, set, nil
	})

	// ── terrapod_oidc_grants ─────────────────────────────────────────
	//
	// The INBOUND direction, which is the inverse of the signing keys above and is
	// constantly confused with them: those are Terrapod publishing an issuer for a cloud
	// to federate TO; these are the issuers Terrapod accepts tokens FROM. An agent
	// diagnosing "my pipeline cannot authenticate" needs to know which it is looking at.
	type oidcGrantsIn struct{}
	// The SDK requires an object at the top level, so a bare slice is refused. `count`
	// also makes the empty case legible: zero grants is the DEFAULT state, not an
	// error, and an agent reading an empty array cannot tell those apart.
	type oidcGrantsOut struct {
		Count  int                  `json:"count"`
		Grants []terrapod.OIDCGrant `json:"grants"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_grants",
		Description: "List the inbound OIDC grants (#2782) — what a workload identity ASSUMES to obtain a short-lived " +
			"Terrapod token, under an issuer this deployment's Helm chart declares. THE INVERSE of " +
			"terrapod_oidc_signing_keys: those are Terrapod publishing an issuer for a CLOUD to federate to, for a " +
			"run's own identity; these are issuers Terrapod accepts tokens FROM, so a CI pipeline can authenticate " +
			"without a long-lived token. Read this when a pipeline's exchange is refused. Per grant: `name`, `issuer` " +
			"(the NAME of a declared issuer, never its URL — the URL is the chart's to change), `conditions`, `roles`, " +
			"`enabled`, `issuer-declared` and `last-used-at`. THE CALLER NAMES ONE GRANT AND RECEIVES EXACTLY ITS " +
			"`roles`: the exchange takes a required `grant` attribute, as AWS takes a RoleArn and Vault takes `role=`, " +
			"so a pipeline whose token satisfies three grants still assumes only the one it named and nothing is " +
			"merged. Naming one can only SELECT among the grants that token already satisfies and can never widen what " +
			"it reaches — the named grant must still be for the token's own issuer, still be enabled, and still have " +
			"every condition hold. TWO FIELDS DECIDE MOST DIAGNOSES. `issuer-declared` FALSE means the chart no longer " +
			"declares that issuer, so the grant is inert and every exchange under it is refused — removing an issuer " +
			"IS the withdrawal of trust, and the row is deliberately kept rather than deleted so this is visible. " +
			"`enabled` FALSE is the reversible half of a revocation, done on purpose. CONDITIONS ARE AND, AND EXACT " +
			"EQUALITY: every claim named must be present on the presented token with exactly that value, and a claim " +
			"the token does not carry REFUSES. That is the opposite of login claim mapping, where an absent claim " +
			"skips its rule and any one matching rule grants — so do not reason about one from the other. `roles` is " +
			"the whole of what the exchanged token reaches, never an addition to anything. Any role may appear there, " +
			"`admin` included -- so read the conditions beside it, which are the only thing bounding who may assume " +
			"it. An empty list means no grant is configured, " +
			"which is the default: declaring an issuer in the chart grants nothing by itself. Read-only; requires " +
			"platform admin or audit.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ oidcGrantsIn) (*mcp.CallToolResult, oidcGrantsOut, error) {
		out, err := c.ListOIDCGrants(ctx)
		if err != nil {
			return errResult(err), oidcGrantsOut{}, nil
		}
		return nil, oidcGrantsOut{Count: len(out), Grants: out}, nil
	})

	// ── terrapod_oidc_trust_issuers ──────────────────────────────────
	//
	// Without this an agent cannot tell a MISTYPED issuer from a WITHDRAWN one: both
	// show as `issuer-declared: false` on the grant, and the fix differs completely.
	type oidcTrustIssuersIn struct{}
	type oidcTrustIssuersOut struct {
		Count   int                       `json:"count"`
		Issuers []terrapod.DeclaredIssuer `json:"issuers"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_oidc_trust_issuers",
		Description: "List the OIDC issuers this deployment's Helm chart declares as trust roots for inbound federation " +
			"(#2782) — what a grant's `issuer` may name. READ THIS BESIDE terrapod_oidc_grants: a grant reporting " +
			"`issuer-declared: false` is either naming an issuer that was WITHDRAWN from the chart or one that was " +
			"MISTYPED, and those look identical on the grant while needing opposite fixes. Per issuer: " +
			"`name`, `issuer-url`, `audience` and `is-self`. The list is Helm configuration and cannot be changed " +
			"through the API at all, deliberately — adding an issuer is adding a root of trust, so it is an operator's " +
			"act on `api.config.oidc_trust.issuers`, not an agent's. An EMPTY list means no inbound federation is " +
			"configured; that is the default, and it is why an exchange is refused on a deployment nobody has set up. " +
			"`self` appears only when this deployment also publishes its own issuer, and is absent otherwise because " +
			"there would be no self-signed tokens for anything to present. Read-only; requires platform admin or audit.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ oidcTrustIssuersIn) (*mcp.CallToolResult, oidcTrustIssuersOut, error) {
		out, err := c.ListDeclaredOIDCIssuers(ctx)
		if err != nil {
			return errResult(err), oidcTrustIssuersOut{}, nil
		}
		return nil, oidcTrustIssuersOut{Count: len(out), Issuers: out}, nil
	})

	// ── terrapod_oidc_audience_defaults ──────────────────────────────
	// The write-side tools warn an agent that a workspace reports its
	// `oidc-audiences` as the MERGED view, so writing it back promotes every
	// inherited entry into a permanent override. Without this tool that warning
	// names a trap with no way out: the agent cannot see the catalogue, so it
	// cannot compute what the workspace actually owns.
	type oidcAudienceDefaultsIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_oidc_audience_defaults",
		Description: "Report the deployment-wide cloud identity audience CATALOGUE that every workspace's own `oidc-audiences` override merges over (#1901). Read this BEFORE writing `oidc_audiences` on a workspace, and subtract it from what a workspace reports: a workspace read returns the MERGED map with no indication of which entries it owns, so writing that value back would promote every INHERITED entry into a permanent override on that workspace -- which then stops tracking the catalogue when an operator changes it. The difference between the two is the workspace's actual override. A MAP keyed on the provider configuration a token is minted for: the bare provider type exactly as a `provider` block writes it (`aws`, `vault`), or `type.alias` for one aliased configuration (`aws.west`); the alias is part of the KEY and `vault.eu` is answered by a `vault` entry when there is no `vault.eu` one (lookup is specific-then-general). Each value is always a list of opaque audience strings the federation target itself named -- nothing here is specific to any one cloud, because Terrapod only mints an OIDC JWT and the runner writes it to a file. `issuer-enabled` is reported separately and the distinction matters for diagnosis: an EMPTY catalogue and a DISABLED issuer produce the same symptom (\"my workspace minted nothing\") and only the first is fixed by adding audiences. An empty catalogue is the default and is not an error. Read-only; any authenticated user, because a workspace read already discloses that workspace's merged audiences to anyone who can read it and knowing an audience grants nothing on its own -- the federation target's own trust policy is the gate, and minting needs a phase-bound runner token scoped to a run on that workspace.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ oidcAudienceDefaultsIn) (*mcp.CallToolResult, *terrapod.OIDCAudienceDefaults, error) {
		defaults, err := c.GetOIDCAudienceDefaults(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, defaults, nil
	})

	// ── terrapod_ansible_execution_environments ──────────────────────
	// The write-side tools accept `ansible_version` and
	// `ansible_execution_environment` and the server validates both, so without
	// this an agent's only way to find an acceptable value is to attempt a write
	// and read the 422 -- and for the built-in half the set is not static.
	type ansibleEEIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_ansible_execution_environments",
		Description: "List the Ansible execution environments this deployment can run -- read this BEFORE setting `ansible_version` or `ansible_execution_environment` on a workspace, because the server refuses a value it cannot run and the acceptable set is not static. Two KINDS come back together and the precedence between them is not symmetric: a `built-in` entry is one ansible-core LINE (`2.21`) whose image Terrapod builds and republishes, selected by `ansible_version`; an `operator` entry is an image the operator added under a `label`, selected by `ansible_execution_environment`, and it OVERRIDES `ansible_version` entirely -- so a workspace carrying a label ignores its line, and setting a line on such a workspace changes nothing about what runs. Each entry carries the `image` reference a run would execute in, resolved by the server's own resolver, so it cannot drift from what actually runs. READ `listing` BEFORE DRAWING ANY CONCLUSION FROM AN EMPTY LIST: the built-in set is read from a container registry, so `complete` means the registry answered and an absent line genuinely does not exist, while `unknown` means the set could not be determined -- and in that state the server ACCEPTS any line rather than refusing one it cannot confirm, because refusing would make an ordinary workspace edit depend on registry reachability. So with `unknown` do NOT tell the user this deployment has no environments and do NOT refuse to set a line they asked for; say the set could not be confirmed and proceed. An empty list with `complete` is a real answer (the deployment publishes nothing and every line will be refused); an empty list with `unknown` means nothing at all. Operator entries are always authoritative either way -- they come from the deployment's own configuration, not from a registry. Read-only; any authenticated user, because the answer is which images this deployment can pull and reveals nothing an operator's own configuration does not.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ ansibleEEIn) (*mcp.CallToolResult, *terrapod.AnsibleExecutionEnvironments, error) {
		available, err := c.ListAnsibleExecutionEnvironments(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, available, nil
	})

	// ── terrapod_storage_locations ───────────────────────────────────
	// The write side accepts `storage_location` on a workspace and the server
	// validates it against configuration an agent cannot otherwise see, so
	// without this the only way to find an acceptable value is to attempt a
	// create and read the 422 -- and because the attribute is create-only, that
	// attempt costs a workspace rather than a retry.
	type storageLocationsIn struct{}
	type storageLocationOut struct {
		// Name is the value to send as a workspace's `storage_location`.
		Name string `json:"name"`
		// Backend is s3, azure or gcs. Never filesystem -- the server refuses
		// that configuration for a location.
		Backend string `json:"backend"`
	}
	type storageLocationsOut struct {
		// Count is stated rather than left to be inferred from the array,
		// because zero is the ORDINARY answer here (a single-store deployment)
		// and an agent reading an empty array is more likely to treat it as a
		// failure than as a fact. A wrapper is also required: MCP refuses an
		// output schema that is not an object, so a bare slice cannot be
		// returned.
		Count     int                  `json:"count"`
		Locations []storageLocationOut `json:"locations"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_storage_locations",
		Description: "List the named storage locations this deployment has, so a workspace can be pointed at one -- read this BEFORE setting `storage_location`, because the server refuses any name it has not been configured with and the set is deployment configuration you cannot otherwise discover. THREE THINGS THAT WILL OTHERWISE COST YOU A 422. First, `storage_location` IS SET AT CREATE AND CANNOT BE CHANGED afterwards: the workspace update path refuses any value differing from the stored one, so offer the choice when creating a workspace and treat it as read-only on an existing one -- moving a workspace's data between locations is not something this API does. Second, `default` IS NOT A LOCATION and must NEVER be sent: it is the ABSENCE of one, the server refuses the literal string, and it does not appear in this list. To use the deployment's main store, OMIT the attribute or send null. Third, AN EMPTY LIST IS A REAL AND ORDINARY ANSWER -- it means this deployment has a single object store, which is the default configuration, so there is no choice to offer and `storage_location` should simply be left unset. Do not report it as a failure or as a missing feature. Each entry carries only `name` (the value to send) and `backend` (s3, azure or gcs). A location's bucket, region, endpoint and credentials are deployment configuration and are deliberately not exposed here. What a location governs is where that workspace's own objects live -- its state, plans, logs, configuration versions and inventory. Registry artifacts, caches and backups stay on the default store regardless, because they are keyed by repository or digest rather than by workspace and are shared. Read-only; any authenticated user, because anyone who may set the attribute needs the valid values, and the names of locations already in use are readable from the workspaces themselves.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ storageLocationsIn) (*mcp.CallToolResult, *storageLocationsOut, error) {
		locations, err := c.ListStorageLocations(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		out := &storageLocationsOut{Locations: make([]storageLocationOut, 0, len(locations))}
		for _, l := range locations {
			out.Locations = append(out.Locations, storageLocationOut{Name: l.Name, Backend: l.Backend})
		}
		out.Count = len(out.Locations)
		return nil, out, nil
	})

	// ── terrapod_vault_status ────────────────────────────────────────
	type vaultStatusIn struct{}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_vault_status",
		Description: "Report the sampled status of every configured OpenBao (or HashiCorp Vault) instance Terrapod reads variable values from (#1663) — the first thing to read when an OpenBao/Vault-sourced variable will not resolve. Per instance: `reachable` plus sys/health (`initialized`, `sealed`, `standby`, `version`); `login-ok` with the configured auth method (kubernetes, jwt, approle or token) and `ttl-seconds` of Terrapod's token; `tls-trust` (instance-ca = verified against that instance's own CA only, global-bundle = the chart's caBundle, default = the system store, skip-verify); and `last-error`, the last failed resolution from any run ({class, message, at} — class VaultUnavailable means runs are waiting in queued, VaultDenied means a policy or login refusal, VaultNotFound a wrong path). Every probe field is NULL when unknown — not yet sampled, or not attempted (a sealed server is never logged in to) — which is NOT the same as false. The status is sampled once a minute on the server, never by this call, so `checked-at` says how fresh it is. `enabled` false means the value source is off. Never returns a secret value. Read-only; requires platform admin or audit.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ vaultStatusIn) (*mcp.CallToolResult, *terrapod.VaultStatus, error) {
		st, err := c.GetVaultStatus(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, st, nil
	})

	// ── terrapod_vault_reference_check ───────────────────────────────
	type vaultRefCheckIn struct {
		WorkspaceID   string         `json:"workspace_id,omitempty" jsonschema:"the workspace (ws-...) the variable belongs to; give this or variable_set_id"`
		VariableSetID string         `json:"variable_set_id,omitempty" jsonschema:"the variable set (varset-...) the variable belongs to; give this or workspace_id (platform admin only)"`
		Reference     map[string]any `json:"reference,omitempty" jsonschema:"an OpenBao/Vault reference exactly as a vault-sourced variable's value holds it, e.g. {\"mount\":\"secret\",\"path\":\"apps/x\",\"field\":\"token\"} with optional vault, engine (kv2|dynamic), method, data and file; give this or variable_id"`
		VariableID    string         `json:"variable_id,omitempty" jsonschema:"check the reference a stored vault-sourced variable (var-...) already holds; give this or reference"`
		Key           string         `json:"key,omitempty" jsonschema:"the variable key a file name defaults to; optional"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_vault_reference_check",
		Description: "Check an OpenBao/Vault variable reference WITHOUT resolving it (#1663): use it before creating an OpenBao/Vault-sourced variable, or to diagnose one that fails. Reports, in order, in `checks` (each pass/fail/skipped/unknown with a detail): `parses` (the reference and its file block are valid — the same validation a variable write applies); `instance` (the named or default instance exists); `path-allowed` (inside the instance's paths allow-list); `readable` (Terrapod's token may read the path, asked with sys/capabilities-self on `read-path` — the policy path, which for kv-v2 includes the data/ segment the reference omits — so it reads NOTHING and mints nothing); `fields-present` (kv-v2 only: the secret is read to list its key NAMES in `keys`, and `missing-fields` names any field, template tag or format field the reference needs that is absent). A DYNAMIC engine (database/creds, aws/creds, pki/issue) is NEVER read — each read would mint a credential — so `keys` stays null with note `dynamic-not-read`; `readable` is the strongest answer available for one. `unknown` means the server could not answer (sealed, unreachable), not that the check failed. Other notes: `keys-need-plan-permission` (you have var:write but not run:plan here, so key names are withheld), `local-execution` (the workspace runs locally, where an OpenBao/Vault reference never resolves), `vault-disabled`. Never returns a secret value. Needs var:write on the workspace (or platform admin for a variable set); rate-limited to 20 checks a minute per user.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in vaultRefCheckIn) (*mcp.CallToolResult, *terrapod.VaultReferenceCheck, error) {
		if (in.WorkspaceID == "") == (in.VariableSetID == "") {
			return errText("give exactly one of workspace_id and variable_set_id"), nil, nil
		}
		if (in.Reference == nil) == (in.VariableID == "") {
			return errText("give exactly one of reference and variable_id"), nil, nil
		}
		opts := terrapod.VaultReferenceCheckOptions{
			Reference: in.Reference, VariableID: in.VariableID, Key: in.Key,
		}
		var (
			res *terrapod.VaultReferenceCheck
			err error
		)
		if in.WorkspaceID != "" {
			res, err = c.CheckWorkspaceVaultReference(ctx, in.WorkspaceID, opts)
		} else {
			res, err = c.CheckVariableSetVaultReference(ctx, in.VariableSetID, opts)
		}
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, res, nil
	})

	// ── terrapod_role_reach ──────────────────────────────────────────
	type roleReachIn struct {
		Role     string `json:"role" jsonschema:"the custom role name whose reach to resolve"`
		PageSize int    `json:"page_size,omitempty" jsonschema:"how many matched workspaces to list (default 25, max 100); the counts always span the whole fleet regardless"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_role_reach",
		Description: "Resolve which workspaces a custom RBAC role actually grants on, and WHY. Terrapod has no teams or groups: access comes from a role's allow/deny label and name rules matched against workspace labels, which means 'who can touch this' is not readable from the role definition alone once an estate is large. Use this before changing a role, and to answer 'what would this role reach' without reading every workspace. `granted-count`/`denied-count` are aggregates over the WHOLE fleet, not over the returned page, so trust them even when `workspaces` is a short list. Each entry carries `reason` naming the rule responsible (`allow-label:env=prod`, `deny-name`, …) and `capabilities`, the capability set the role resolves to THERE. `denied` lists what an allow rule matched and a deny rule then removed — the difference between an intended exclusion and a typo. Read `notes` before concluding the role is the only thing granting access: `has-owner` means the workspace owner holds admin regardless, `everyone-floor` means it is readable by anyone, and `catalog-clamped` means the workspace is catalog-managed so every non-platform-admin grant is capped at read (a role granting write there does NOT give write). Built-in roles are rejected: `admin` and `audit` grant through the platform path on every workspace, so a label-reach figure for them would be true and misleading. `axes` breaks the answer down by capability axis — workspace, pool, registry (modules and providers), catalog — because one rule reaches all of them, and reading only the workspace numbers answers a quarter of the question. A role with `allow-all` set grants estate-wide (reason `allow-all`); deny rules still apply to it. Read-only.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in roleReachIn) (*mcp.CallToolResult, *terrapod.RoleReach, error) {
		if in.Role == "" {
			return errText("role is required"), nil, nil
		}
		var opts *terrapod.RoleReachOptions
		if in.PageSize > 0 {
			opts = &terrapod.RoleReachOptions{PageSize: in.PageSize}
		}
		reach, err := c.PreviewRoleReach(ctx, in.Role, opts)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, reach, nil
	})

	// ── terrapod_resource_access ─────────────────────────────────────
	type resourceAccessIn struct {
		Kind string `json:"kind" jsonschema:"the resource type: workspaces, agent-pools, registry-modules, registry-providers or catalog-items"`
		ID   string `json:"id" jsonschema:"the resource id (ws-..., apool-..., or a bare uuid for registry and catalog items)"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_resource_access",
		Description: "Answer 'who can reach THIS?' for one resource — the inverse of terrapod_role_reach. Terrapod has no teams or groups: access comes from each role's allow/deny label and name rules matched against the resource, so the answer is not readable from the resource itself. Returns every role whose rules match, with `reason` naming the responsible rule, `capabilities` the role resolves to there, and `held-by`, the identities actually holding it — a role nobody holds reaches nothing in practice, and that is often the finding. `denied-roles` are roles an allow rule matched and a deny rule then removed, which distinguishes an intended exclusion from a typo. CRITICAL: read `platform-paths` before treating `roles` as the whole answer. A list of roles reads as complete when it is not — `platform-admin` reaches everything, `owner` means the resource owner holds admin regardless of any role, `everyone-floor` means an access:everyone label makes it readable by anyone, and `catalog-clamped` means a catalog-managed workspace caps every non-platform-admin grant at read. Reporting only the roles would understate who can touch it. Unpaged (roles are few). Read-only; requires platform admin or audit, since the answer draws on the whole role set.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in resourceAccessIn) (*mcp.CallToolResult, *terrapod.ResourceAccess, error) {
		if in.Kind == "" || in.ID == "" {
			return errText("kind and id are required"), nil, nil
		}
		acc, err := c.GetResourceAccess(ctx, in.Kind, in.ID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, acc, nil
	})

	// ── terrapod_workspace_architecture_critique ─────────────────────
	type wsCritiqueIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) whose current-state architecture critique to fetch"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_workspace_architecture_critique",
		Description: "Get the AI architecture critique of a workspace's CURRENT deployed system, inferred from its latest state (the optional ai_architecture feature). OpenTofu/Terraform workspaces only — the critique reads Terraform state, so ask it of a Pulumi workspace and there is nothing for it to describe. Unlike a run's plan summary — which reviews a change — this reviews the system as it EXISTS, across reliability/security/cost/operations/scalability. Every finding is grounded (security ← the Checkov/Trivy scanner, carrying the rule id in `grounded_in`; cost ← the cost engine; reliability/operations ← state + resource graph) and anchored to a resource address; concerns the model couldn't judge from the data are listed under `deferred` rather than guessed. Returns the inferred `architecture` (summary, tiers, data stores, blast radius), an overall `risk-level`, and ranked `findings`. Returns 'not available' when the feature is disabled, the workspace has no state, or no critique exists for the current state yet. Branch on `status`: ready | pending | skipped | errored.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in wsCritiqueIn) (*mcp.CallToolResult, *terrapod.ArchitectureCritique, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		cr, err := c.GetArchitectureCritique(ctx, in.WorkspaceID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, cr, nil
	})

	// ── terrapod_run_cost ────────────────────────────────────────────
	type runCostIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose plan cost delta to fetch"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_cost",
		Description: "Get a run's monthly cost estimate — the plan's cost DELTA: the projected monthly total, the delta this run introduces, the previous total, per-resource costs, and unpriced resources (native cost engine — data only, no AI). Returns 'not available' when the run produced no cost estimate.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runCostIn) (*mcp.CallToolResult, *terrapod.CostEstimate, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		e, err := c.GetRunCostEstimate(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, e, nil
	})

	// ── terrapod_run_security_scan ───────────────────────────────────
	// A bare scan cannot answer "why is there none". The server sends a reason
	// precisely so a null is not unexplained (#1567) — a Pulumi run is never
	// scanned, and an agent told only "null" reads that as "nothing found".
	type runScanOut struct {
		Scan               *terrapod.SecurityScan `json:"scan"`
		NotEvaluatedReason string                 `json:"not_evaluated_reason,omitempty"`
		Summary            map[string]any         `json:"summary,omitempty"`
	}

	type runScanIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose IaC security-scan result to fetch"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_run_security_scan",
		Description: "Get a run's deterministic IaC security-scan result (Checkov/Trivy misconfiguration scan). Returns the engine, enforcement level (off/advisory/enforced), severity threshold, outcome (passed/failed/errored), the normalised findings (rule id, severity, resource, file:line), a summary (total + blocking counts), and any override. When there is no scan, `not_evaluated_reason` says why — a run whose engine is never scanned is not the same as a clean one.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runScanIn) (*mcp.CallToolResult, *runScanOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		st, err := c.GetRunSecurityScanStatus(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, &runScanOut{
			Scan:               st.Scan,
			NotEvaluatedReason: st.NotEvaluatedReason,
			Summary:            st.Summary,
		}, nil
	})

	// ── terrapod_run_ai_policy ───────────────────────────────────────
	type runAIPolicyIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose AI policy verdict to fetch"`
	}
	// The evaluation alone cannot answer "is this run held" — a mandatory gate
	// holds a run with NO verdict recorded just as it holds one that denied,
	// and the row is absent in the first case. So the meta rides alongside it:
	// without this the tool returned a bare null for a run stuck indefinitely,
	// and the agent had no way to learn that the override tool was the fix.
	type runAIPolicyOut struct {
		Evaluation         *terrapod.AIPolicyEvaluation `json:"evaluation"`
		Blocking           bool                         `json:"blocking"`
		NotEvaluatedReason string                       `json:"not_evaluated_reason,omitempty"`
		EnforcementLevel   string                       `json:"enforcement_level,omitempty"`
		RunStatus          string                       `json:"run_status,omitempty"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_ai_policy",
		Description: "Get a run's AI policy gate verdict (#1766): the model's allow/deny ruling against the operator's " +
			"natural-language deny criteria, the reasons it matched (criterion + the terraform address), the summary's " +
			"risk level, the enforcement level (advisory/mandatory), the outcome (passed/failed/errored) and any override. " +
			"Note `errored` BLOCKS under a mandatory gate rather than passing: the gate fails closed, so a verdict that " +
			"could not be reached is not consent, and `error` says why (a spent token budget reads differently from a model " +
			"fault). `evaluation` is null when no verdict is recorded, which does NOT mean the run is free: " +
			"read `blocking`, which is the server's own answer to whether this gate is holding the run and is " +
			"true even with no verdict — that is the state a stuck run sits in, and terrapod_run_ai_policy_override " +
			"is what releases it. `not_evaluated_reason` distinguishes \"waiting for a verdict\" from \"no verdict " +
			"is coming\" — the gate being off, the engine not being ruled on (Pulumi), or the verdict simply not " +
			"having landed. `enforcement_level` here is the workspace's CURRENT setting, which can differ from the " +
			"one inside `evaluation` — that one is snapshotted at evaluation time, deliberately.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runAIPolicyIn) (*mcp.CallToolResult, *runAIPolicyOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		st, err := c.GetRunAIPolicyStatus(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, &runAIPolicyOut{
			Evaluation:         st.Evaluation,
			Blocking:           st.Blocking,
			NotEvaluatedReason: st.NotEvaluatedReason,
			EnforcementLevel:   st.EnforcementLevel,
			RunStatus:          st.RunStatus,
		}, nil
	})

	// ── terrapod_run_policy_checks ───────────────────────────────────
	type runPolicyChecksIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose policy checks to fetch"`
	}
	type policyCheckWithOutput struct {
		terrapod.PolicyCheck
		Output string `json:"output"`
	}
	type runPolicyChecksOut struct {
		Checks []policyCheckWithOutput `json:"policy_checks"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_policy_checks",
		Description: "Get a run's policy checks as the tofu/terraform CLI sees them: one for its OPA policy sets and one for its " +
			"IaC security scan, each present only if that gate ran. Both engines evaluate OPA policy sets; a Pulumi run " +
			"has no security-scan check at all, so its absence there is by design rather than a gate that failed to run. " +
			"Each has a status (passed, soft_failed, overridden), " +
			"whether it can be overridden and whether you may, and its output (the failing policies' deny messages, or the " +
			"scan findings, worst first). A soft_failed check is what holds a run in policy_override (or, in the 1.x " +
			"vocabulary, planning with blocked-by policy or security-scan).",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runPolicyChecksIn) (*mcp.CallToolResult, *runPolicyChecksOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		checks, err := c.ListRunPolicyChecks(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		out := &runPolicyChecksOut{Checks: make([]policyCheckWithOutput, 0, len(checks))}
		for _, pc := range checks {
			text, err := c.GetPolicyCheckOutput(ctx, pc.ID)
			if err != nil {
				return errResult(err), nil, nil
			}
			out.Checks = append(out.Checks, policyCheckWithOutput{PolicyCheck: pc, Output: text})
		}
		return nil, out, nil
	})

	// ── terrapod_run_host_results ────────────────────────────────────
	type runHostResultsIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose per-host results to fetch"`
	}
	type runHostResultsOut struct {
		Hosts  []*terrapod.RunHostResult `json:"hosts"`
		Events []*terrapod.RunHostEvent  `json:"failure_events"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_host_results",
		Description: "Get a CONFIGURE run's outcome per host, which is how an Ansible run reports: one row per host with " +
			"ok/changed/failures/skipped/rescued/ignored counts and a derived status, plus every failed or unreachable " +
			"task event. A plan or apply run has no hosts and returns empty. " +
			"Two things here are not what they look like, and both matter for what you conclude. " +
			"A host with status not-reached has null counts: the run targeted it and Ansible never reported on it, " +
			"which happens under `serial:` with `any_errors_fatal:` because only the batch that ran is reported — " +
			"so it is NOT a success and the nulls distinguish it from a genuine zero. " +
			"And saw_unreachable is the honest reachability signal rather than the unreachable count: with " +
			"`ignore_unreachable: true` Ansible reports unreachable=0 and ignored=1 while the host was in fact " +
			"unreachable. Reachability is also not liveness — a host that is genuinely dead reports ok for any task " +
			"that needs no connection, such as a controller-side debug — so do not present a host's status as a " +
			"health check. Only failures and unreachables are returned as events; everything else Ansible reported " +
			"is in the run's event-stream artifact, so an empty failure_events means nothing failed rather than " +
			"nothing happened. That artifact is NOT returned here: it carries every module's whole return value " +
			"and is gated a tier higher (state:read), so read it over HTTP at " +
			"GET /api/v1/runs/{id}/host-events/stream if you hold that permission. It also lives under artifact " +
			"retention, so for an older run it may be gone while these summary rows remain — a 410 there means " +
			"retention deleted it, NOT that the run did nothing, and the two must not be conflated when you " +
			"report what a run did.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runHostResultsIn) (*mcp.CallToolResult, *runHostResultsOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		hosts, err := c.ListRunHostResults(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		events, err := c.ListRunHostEvents(ctx, in.RunID, "")
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, &runHostResultsOut{Hosts: hosts, Events: events}, nil
	})

	// ── terrapod_run_compliance_report ──────────────────────────────
	type runComplianceReportIn struct {
		RunID string `json:"run_id" jsonschema:"the run id (run-... or a bare uuid) whose compliance report to fetch"`
	}
	type runComplianceReportOut struct {
		Report *terrapod.RunComplianceReport `json:"compliance_report"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_run_compliance_report",
		Description: "Fetch an audit-ready compliance report for a run, combining OPA policy set evaluations, " +
			"security scanning (Checkov/Trivy) findings, post-plan decision verdicts, and overall compliance verdict " +
			"(COMPLIANT, NON_COMPLIANT, OVERRIDDEN, PENDING_REVIEW).",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in runComplianceReportIn) (*mcp.CallToolResult, *runComplianceReportOut, error) {
		if in.RunID == "" {
			return errText("run_id is required"), nil, nil
		}
		report, err := c.GetRunComplianceReport(ctx, in.RunID)
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, &runComplianceReportOut{Report: report}, nil
	})

	// ── terrapod_policy_set_list ─────────────────────────────────────
	type policySetsIn struct{}
	type policySetsOut struct {
		Count      int                  `json:"count"`
		PolicySets []terrapod.PolicySet `json:"policy_sets"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_policy_set_list",
		Description: "List the OPA policy sets and how each is scoped. Requires platform admin. " +
			"This is what answers \"why was this run blocked\" and \"what governs this workspace\" — a run's " +
			"own policy checks say which set failed, this says what that set is and who else it applies to. " +
			"`enforcement-level` is the field that decides whether a failure blocks: `mandatory` holds the apply " +
			"until an admin overrides, `advisory` only records a warning, so an advisory set failing is not why " +
			"an apply is stuck. `enabled` false means the set is evaluated against nothing whatever its scope. " +
			"Scope reads as `global-scope` (every workspace) OR the allow rules, minus the deny rules, which " +
			"always win — and each label key binds a LIST of accepted values, so {\"env\": [\"prod\", \"stg\"]} " +
			"means \"env is prod OR stg\". A `vcs-last-error` is worth surfacing unprompted: a set that cannot " +
			"sync is still evaluated, against whatever it last managed to fetch, so the policies in the " +
			"repository and the policies being enforced may differ. " +
			"`shared-evaluation` changes how to read a failure: with it on, the set's policies, helper " +
			"rules and data files are evaluated together in one pass, so a denial is attributed to the SET " +
			"and not to any one policy — do not report which policy failed for such a set, because nothing " +
			"knows. `support-file-names` lists the data files and helpers the sync picked up; a set whose " +
			"policies read `data.something` and whose support-file-names is empty is misconfigured, and that " +
			"is worth saying even though the run will not obviously fail because of it.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ policySetsIn) (*mcp.CallToolResult, *policySetsOut, error) {
		items, err := c.ListPolicySets(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		// A nil map or slice marshals to `null`, which fails the derived
		// output schema and takes the whole listing down rather than
		// degrading — the same guard the deleted-workspace tool needs.
		for i := range items {
			if items[i].AllowLabels == nil {
				items[i].AllowLabels = map[string][]string{}
			}
			if items[i].DenyLabels == nil {
				items[i].DenyLabels = map[string][]string{}
			}
			if items[i].SupportFileNames == nil {
				items[i].SupportFileNames = []string{}
			}
		}
		return nil, &policySetsOut{Count: len(items), PolicySets: items}, nil
	})

	// ── terrapod_deleted_workspace_list ──────────────────────────────
	type deletedWSIn struct{}
	type deletedWSOut struct {
		Count   int                         `json:"count"`
		Deleted []terrapod.DeletedWorkspace `json:"deleted_workspaces"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_deleted_workspace_list",
		Description: "List deleted workspaces whose state is still recoverable. Requires platform admin. " +
			"Deleting a workspace removes its rows but not its state blobs; a delete marker keeps them findable " +
			"until the retention window expires, after which they are reaped and the workspace is gone for good — " +
			"so `restorable-until` is the field to act on, and an empty value means retention is disabled and " +
			"nothing is reaped automatically. `marker-reason` distinguishes `deleted` (written by the delete, so " +
			"`deleted-at` is the real deletion time) from `discovered-orphaned` (the reaper found state with no " +
			"marker, so `deleted-at` is merely when it was first seen — treat that date as a floor, not a fact). " +
			"`state-versions-available` is counted from storage at request time, so a partial reap shows up there " +
			"rather than in the marker. `variable-names` carries names and categories ONLY — values are never " +
			"recorded — so use it to tell the user what they will have to recreate after a restore.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, _ deletedWSIn) (*mcp.CallToolResult, *deletedWSOut, error) {
		items, err := c.ListAllDeletedWorkspaces(ctx)
		if err != nil {
			return errResult(err), nil, nil
		}
		// A nil map/slice marshals to `null`, which fails the tool's derived
		// output schema ("want object") and takes the whole call down rather
		// than degrading. The server always sends `{}`/`[]` today, but a
		// marker written by another version need not, and one absent field
		// should not cost the agent the entire listing.
		for i := range items {
			if items[i].Settings == nil {
				items[i].Settings = map[string]any{}
			}
			if items[i].VariableNames == nil {
				items[i].VariableNames = []terrapod.DeletedWorkspaceVariable{}
			}
		}
		return nil, &deletedWSOut{Count: len(items), Deleted: items}, nil
	})
}

// errResult turns a go-terrapod error into an agent-facing tool error,
// distinguishing an expired token (actionable: re-login) from an RBAC denial
// (the user's Terrapod role lacks the capability — re-login won't help).
func errResult(err error) *mcp.CallToolResult {
	var (
		authnErr *terrapod.AuthenticationError
		authzErr *terrapod.AuthorizationError
	)
	switch {
	case errors.As(err, &authnErr):
		return errText("authentication failed — the Terrapod token is missing or expired. " +
			"Ask the user to run `tofu login <host>` and retry. (" + err.Error() + ")")
	case errors.As(err, &authzErr):
		return errText("permission denied — the user's Terrapod role lacks the capability for this action " +
			"(re-login won't help; an admin must grant it). (" + err.Error() + ")")
	default:
		return errText(err.Error())
	}
}

// errText builds a tool result flagged as an error carrying a message the agent
// relays to the user.
func errText(msg string) *mcp.CallToolResult {
	return &mcp.CallToolResult{
		IsError: true,
		Content: []mcp.Content{&mcp.TextContent{Text: msg}},
	}
}
