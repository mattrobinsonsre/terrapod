package autodiscovery_rule

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/types"
	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
)

// The rule templates both Slack settings onto the workspaces it materialises,
// and `slack_triggers` carries the same Optional-only exception it does on
// `terrapod_workspace` -- for the same reason, which is that the column is
// nullable and null is the inherit marker rather than an absence. Asserted here
// too because the two resources are separate schemas: a rule that quietly
// became Optional+Computed would lose the inherit state on its own surface
// while the workspace kept it, which is precisely the per-surface drift the
// parity gate next door exists to catch.
func TestSlackAttributeFlags(t *testing.T) {
	var resp resource.SchemaResponse
	NewResource().Schema(context.Background(), resource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema build error: %v", resp.Diagnostics)
	}

	triggers, ok := resp.Schema.Attributes["slack_triggers"]
	if !ok {
		t.Fatal("slack_triggers attribute is missing")
	}
	if !triggers.IsOptional() {
		t.Error("slack_triggers must be Optional")
	}
	if triggers.IsComputed() {
		t.Error("slack_triggers must NOT be Computed: Optional+Computed cannot tell `= null` " +
			"from an omitted attribute, which would make \"inherit the deployment default\" unsayable")
	}

	enabled, ok := resp.Schema.Attributes["slack_enabled"]
	if !ok {
		t.Fatal("slack_enabled attribute is missing")
	}
	if !enabled.IsOptional() || !enabled.IsComputed() {
		t.Errorf("slack_enabled must be Optional+Computed, got optional=%t computed=%t",
			enabled.IsOptional(), enabled.IsComputed())
	}
}

// All three states of slack_triggers through the real attribute builder, and
// the explicit `null` is the one that matters.
//
// The templated list attributes next to it (`inventory-paths`, `playbooks`)
// OMIT their key when the config value is null, which means "leave the stored
// value alone". Doing that here would leave a server-held list in place while
// this Optional-only attribute planned null, and the apply would fail with
// "Provider produced inconsistent result after apply" -- so `slack-triggers`
// deliberately does not share that loop.
func TestSlackTriggersThreeStatesReachTheAttributes(t *testing.T) {
	cases := []struct {
		name string
		val  types.List
		// present is whether the key appears at all; want is its JSON.
		present bool
		want    string
	}{
		{
			name:    "named events template exactly those",
			val:     listOfStrings(t, "run:needs_attention"),
			present: true,
			want:    `["run:needs_attention"]`,
		},
		{
			name:    "empty list templates posting nothing",
			val:     listOfStrings(t),
			present: true,
			want:    `[]`,
		},
		{
			name:    "null templates inheriting the deployment default",
			val:     types.ListNull(types.StringType),
			present: true,
			want:    `null`,
		},
		{
			name:    "unknown leaves the stored value alone",
			val:     types.ListUnknown(types.StringType),
			present: false,
		},
	}

	for _, tc := range cases {
		for _, phase := range []string{"create", "update"} {
			t.Run(tc.name+"/"+phase, func(t *testing.T) {
				attrs := buildAutodiscoveryRuleAttrs(&autodiscoveryRuleModel{SlackTriggers: tc.val})
				raw, ok := attrs["slack-triggers"]
				if ok != tc.present {
					t.Fatalf("slack-triggers present = %t, want %t", ok, tc.present)
				}
				if !tc.present {
					return
				}
				b, err := json.Marshal(raw)
				if err != nil {
					t.Fatalf("marshal: %v", err)
				}
				if string(b) != tc.want {
					t.Errorf("slack-triggers = %s, want %s", b, tc.want)
				}
			})
		}
	}
}

// The off switch must reach the attributes when explicitly false: the server
// default is TRUE, so dropping a false as "not supplied" would template a rule
// whose workspaces go on posting after an operator asked for silence.
func TestSlackEnabledReachesTheAttributes(t *testing.T) {
	cases := []struct {
		name    string
		val     types.Bool
		present bool
		want    bool
	}{
		{"explicitly false — the whole point of the attribute", types.BoolValue(false), true, false},
		{"explicitly true", types.BoolValue(true), true, true},
		{"omitted", types.BoolNull(), false, false},
		{"unknown", types.BoolUnknown(), false, false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			attrs := buildAutodiscoveryRuleAttrs(&autodiscoveryRuleModel{SlackEnabled: tc.val})
			raw, ok := attrs["slack-enabled"]
			if ok != tc.present {
				t.Fatalf("slack-enabled present = %t, want %t", ok, tc.present)
			}
			if !tc.present {
				return
			}
			if got, isBool := raw.(bool); !isBool || got != tc.want {
				t.Errorf("slack-enabled = %#v, want %t", raw, tc.want)
			}
		})
	}
}

// Read-back keys on NIL rather than len(), unlike `drift-ignore-rules` and
// `security-scan-skip-rules` in the same function -- their columns are NOT NULL
// so null and `[]` are one answer, and this one's are two.
func TestReadRuleDistinguishesNullTriggersFromEmpty(t *testing.T) {
	ctx := context.Background()

	cases := []struct {
		name     string
		attr     string
		wantNull bool
		wantLen  int
	}{
		{"null — inherits the deployment default", `null`, true, 0},
		{"empty — templates posting nothing", `[]`, false, 0},
		{"named events", `["run:completed"]`, false, 1},
		{"absent — nothing to read", ``, true, 0},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			res := &terrapod.Resource{
				ID:         "adr-1",
				Type:       "autodiscovery-rules",
				Attributes: map[string]json.RawMessage{},
			}
			if tc.attr != "" {
				res.Attributes["slack-triggers"] = json.RawMessage(tc.attr)
			}
			var m autodiscoveryRuleModel
			if diags := readAutodiscoveryRuleIntoModel(ctx, res, &m); diags.HasError() {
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
