package workspace

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/types"
	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
)

// slack_triggers is the one collection on this resource that is Optional
// WITHOUT Computed, and the exception is load-bearing rather than an oversight.
//
// Every other collection here is Optional+Computed with UseStateForUnknown, so
// that omitting it means "leave the server's value alone" (#684). That is right
// for them because their columns are NOT NULL with an empty default: null in a
// config and `[]` on the server are the same thing, so there is nothing a
// practitioner loses. This column is NULLABLE and null is a MEANING -- inherit
// `slack.default_triggers` -- and the framework cannot distinguish an explicit
// `= null` from an absent attribute on an Optional+Computed one. Making it
// Computed would therefore put "go back to inheriting the deployment default"
// out of reach from HCL entirely, and leave the SDK's three-state pointer with
// only two reachable states.
func TestSlackTriggersIsOptionalOnly(t *testing.T) {
	var resp resource.SchemaResponse
	NewResource().Schema(context.Background(), resource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema build error: %v", resp.Diagnostics)
	}

	attr, ok := resp.Schema.Attributes["slack_triggers"]
	if !ok {
		t.Fatal("slack_triggers attribute is missing")
	}
	if !attr.IsOptional() {
		t.Error("slack_triggers must be Optional — otherwise it cannot be set from HCL")
	}
	if attr.IsComputed() {
		t.Error("slack_triggers must NOT be Computed: Optional+Computed cannot tell `= null` " +
			"from an omitted attribute, which would make \"inherit the deployment default\" unsayable")
	}
}

// The off switch follows the house pattern for a settable boolean instead:
// Optional+Computed, because the server answers it unconditionally with a
// default of true and a config that never mentions it must not plan a diff.
func TestSlackEnabledIsOptionalAndComputed(t *testing.T) {
	var resp resource.SchemaResponse
	NewResource().Schema(context.Background(), resource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema build error: %v", resp.Diagnostics)
	}

	attr, ok := resp.Schema.Attributes["slack_enabled"]
	if !ok {
		t.Fatal("slack_enabled attribute is missing")
	}
	if !attr.IsOptional() || !attr.IsComputed() {
		t.Errorf("slack_enabled must be Optional+Computed, got optional=%t computed=%t",
			attr.IsOptional(), attr.IsComputed())
	}
}

// The three resolved attributes are read-only AND must carry no
// UseStateForUnknown, which is the half a schema-flag check cannot see.
//
// Each is a function of this workspace's settings and the DEPLOYMENT defaults
// together, so all three change when the config changes and again when an
// operator moves `slack.default_channel` without touching any workspace.
// UseStateForUnknown pins a planned value to prior state, so carrying it here
// would plan the stale answer and then fail the apply with "Provider produced
// inconsistent result after apply" -- on a workspace that had already changed.
// That is the opposite of the `slack_channel` case next door, whose value the
// server stores verbatim and cannot move on its own.
func TestResolvedSlackAttributesAreReadOnlyWithoutUseStateForUnknown(t *testing.T) {
	var resp resource.SchemaResponse
	NewResource().Schema(context.Background(), resource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema build error: %v", resp.Diagnostics)
	}

	for _, name := range []string{
		"effective_slack_channel",
		"effective_slack_triggers",
		"slack_channel_source",
	} {
		attr, ok := resp.Schema.Attributes[name]
		if !ok {
			t.Errorf("%s attribute is missing", name)
			continue
		}
		if attr.IsOptional() || attr.IsRequired() {
			t.Errorf("%s must be Computed-only: it is resolved server-side and nothing writes it", name)
		}
		if !attr.IsComputed() {
			t.Errorf("%s must be Computed", name)
		}
		// Read off the concrete schema types, because the framework's attribute
		// interface does not expose plan modifiers.
		switch a := attr.(type) {
		case schema.StringAttribute:
			if len(a.PlanModifiers) != 0 {
				t.Errorf("%s must carry no plan modifiers; a UseStateForUnknown here plans a "+
					"stale value whenever a deployment default moves", name)
			}
		case schema.ListAttribute:
			if len(a.PlanModifiers) != 0 {
				t.Errorf("%s must carry no plan modifiers; a UseStateForUnknown here plans a "+
					"stale value whenever a deployment default moves", name)
			}
		default:
			t.Errorf("%s is a %T, which this gate cannot read — extend the switch rather than "+
				"dropping the attribute, or it is a public surface nothing checks", name, attr)
		}
	}
}

// All THREE states of slack_triggers, asserted as the JSON go-terrapod will put
// on the wire rather than as the pointer this provider hands it.
//
// The pointer is easy to get right by accident and easy to read wrongly: nil,
// a pointer to a nil slice and a pointer to an empty slice are three values
// that look alike in Go and mean "leave alone", "inherit the deployment
// default" and "post nothing" on the wire. go-terrapod's builders dereference
// the pointer into the attributes map, so marshalling the dereferenced value is
// exactly what the server receives.
func TestSlackTriggersThreeStatesReachTheWire(t *testing.T) {
	ctx := context.Background()

	cases := []struct {
		name string
		val  types.List
		// wantUpdate is the JSON of the dereferenced pointer, or "" for "the
		// key is omitted entirely".
		wantUpdate string
		wantCreate string
	}{
		{
			name:       "named events post exactly those",
			val:        listOfStrings(t, "run:errored", "run:drift_detected"),
			wantUpdate: `["run:errored","run:drift_detected"]`,
			wantCreate: `["run:errored","run:drift_detected"]`,
		},
		{
			name:       "empty list posts nothing",
			val:        listOfStrings(t),
			wantUpdate: `[]`,
			wantCreate: `[]`,
		},
		{
			// The state this attribute exists for, and the only one a plain
			// slice could not express.
			name:       "null goes back to inheriting the deployment default",
			val:        types.ListNull(types.StringType),
			wantUpdate: `null`,
			// Omitted on create: the column starts NULL, so there is nothing to
			// clear and no key to send.
			wantCreate: "",
		},
		{
			name:       "unknown leaves the stored value alone",
			val:        types.ListUnknown(types.StringType),
			wantUpdate: "",
			wantCreate: "",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var m workspaceModel
			m.SlackTriggers = tc.val

			create, diags := buildCreateWorkspaceRequest(ctx, &m)
			if diags.HasError() {
				t.Fatalf("create: %v", diags)
			}
			checkTriggerPtr(t, "create", create.SlackTriggers, tc.wantCreate)

			update, diags := buildUpdateWorkspaceRequest(ctx, &m)
			if diags.HasError() {
				t.Fatalf("update: %v", diags)
			}
			checkTriggerPtr(t, "update", update.SlackTriggers, tc.wantUpdate)
		})
	}
}

// The off switch needs the *bool for the same reason allow_fork_pr_plans does:
// its default is TRUE, so an explicit `false` dropped as "not set" leaves the
// workspace posting after an operator asked for silence.
func TestSlackEnabledReachesTheWire(t *testing.T) {
	ctx := context.Background()

	cases := []struct {
		name string
		val  types.Bool
		want *bool
	}{
		{"explicitly false — the whole point of the attribute", types.BoolValue(false), ptr(false)},
		{"explicitly true", types.BoolValue(true), ptr(true)},
		{"omitted", types.BoolNull(), nil},
		{"unknown (create, no prior state)", types.BoolUnknown(), nil},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var m workspaceModel
			m.SlackEnabled = tc.val

			create, diags := buildCreateWorkspaceRequest(ctx, &m)
			if diags.HasError() {
				t.Fatalf("create: %v", diags)
			}
			checkBoolPtr(t, "create", create.SlackEnabled, tc.want)

			update, diags := buildUpdateWorkspaceRequest(ctx, &m)
			if diags.HasError() {
				t.Fatalf("update: %v", diags)
			}
			checkBoolPtr(t, "update", update.SlackEnabled, tc.want)
		})
	}
}

// The read-back keys on NIL, never on len(). go-terrapod's GetListAttr returns
// nil for JSON null and a non-nil empty slice for `[]`, so the two states
// survive the decode -- and collapsing them with a len() test, which the
// sibling lists in this file legitimately do, would make "posts nothing"
// unholdable in state and plan a diff back to it on every run.
func TestReadWorkspaceIntoModelDistinguishesNullTriggersFromEmpty(t *testing.T) {
	ctx := context.Background()

	cases := []struct {
		name     string
		stored   []string
		wantNull bool
		wantLen  int
	}{
		{"null — inherits the deployment default", nil, true, 0},
		{"empty — posts nothing", []string{}, false, 0},
		{"named events", []string{"run:completed"}, false, 1},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var m workspaceModel
			ws := &terrapod.Workspace{ID: "ws-a", Name: "a", SlackTriggers: tc.stored}
			if diags := readWorkspaceIntoModel(ctx, ws, &m); diags.HasError() {
				t.Fatalf("read: %v", diags)
			}
			if got := m.SlackTriggers.IsNull(); got != tc.wantNull {
				t.Errorf("slack_triggers IsNull() = %t, want %t — null and [] are different "+
					"server states here", got, tc.wantNull)
			}
			if got := len(m.SlackTriggers.Elements()); got != tc.wantLen {
				t.Errorf("slack_triggers length = %d, want %d", got, tc.wantLen)
			}
		})
	}
}

// effective_slack_triggers has the same nil test for a DIFFERENT meaning: the
// server sends null only when nothing at either level narrowed the set, and
// sends the explicit list whenever a workspace or a default named one -- even
// when it names all four. So null is "every event, by default" and a
// four-element list is "every event, deliberately", and a reader can tell them
// apart.
func TestReadWorkspaceIntoModelResolvedSlack(t *testing.T) {
	ctx := context.Background()

	var m workspaceModel
	ws := &terrapod.Workspace{
		ID: "ws-a", Name: "a",
		SlackEnabled:           true,
		EffectiveSlackChannel:  "#ops",
		EffectiveSlackTriggers: nil,
		SlackChannelSource:     "default",
	}
	if diags := readWorkspaceIntoModel(ctx, ws, &m); diags.HasError() {
		t.Fatalf("read: %v", diags)
	}
	if !m.EffectiveSlackTriggers.IsNull() {
		t.Error("a null effective set must stay null: it means every event applies because " +
			"nothing narrowed it, which an empty list would report as the opposite")
	}
	if m.EffectiveSlackChannel.ValueString() != "#ops" {
		t.Errorf("effective_slack_channel = %q, want %q", m.EffectiveSlackChannel.ValueString(), "#ops")
	}
	if m.SlackChannelSource.ValueString() != "default" {
		t.Errorf("slack_channel_source = %q, want %q", m.SlackChannelSource.ValueString(), "default")
	}
	if !m.SlackEnabled.ValueBool() {
		t.Error("slack_enabled must read back concrete: the server answers it unconditionally")
	}

	// And the resolved set reads back as the list it is when one was named.
	var m2 workspaceModel
	ws.EffectiveSlackTriggers = []string{"run:errored"}
	if diags := readWorkspaceIntoModel(ctx, ws, &m2); diags.HasError() {
		t.Fatalf("read: %v", diags)
	}
	if m2.EffectiveSlackTriggers.IsNull() || len(m2.EffectiveSlackTriggers.Elements()) != 1 {
		t.Errorf("effective_slack_triggers = %v, want a one-element list", m2.EffectiveSlackTriggers)
	}
}

// checkTriggerPtr asserts what the pointer will MARSHAL to, which is the thing
// the server sees. want == "" means the key is omitted (a nil pointer).
func checkTriggerPtr(t *testing.T, phase string, got *[]string, want string) {
	t.Helper()
	if want == "" {
		if got != nil {
			b, _ := json.Marshal(*got)
			t.Errorf("%s: expected the key to be omitted, got %s", phase, b)
		}
		return
	}
	if got == nil {
		t.Fatalf("%s: expected %s on the wire, got a nil pointer (the key is omitted, which "+
			"means \"leave alone\" rather than anything this case asked for)", phase, want)
	}
	b, err := json.Marshal(*got)
	if err != nil {
		t.Fatalf("%s: marshal: %v", phase, err)
	}
	if string(b) != want {
		t.Errorf("%s: wire value = %s, want %s", phase, b, want)
	}
}

func listOfStrings(t *testing.T, vals ...string) types.List {
	t.Helper()
	elems := make([]attr.Value, 0, len(vals))
	for _, v := range vals {
		elems = append(elems, types.StringValue(v))
	}
	l, diags := types.ListValue(types.StringType, elems)
	if diags.HasError() {
		t.Fatalf("building list: %v", diags)
	}
	return l
}
