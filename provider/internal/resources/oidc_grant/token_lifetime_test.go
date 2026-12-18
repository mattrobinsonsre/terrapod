package oidc_grant

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"strings"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/types"
)

// The two nullable lifetimes (#2782). A grant may name the DEFAULT lifetime of the token
// an exchange mints and its own CEILING on that lifetime -- Vault's `token_ttl` and
// `token_max_ttl` -- and both are nullable, where null means inherit: one hour for the
// default, the deployment's `auth.service_token_max_ttl_hours` for the ceiling.
//
// Everything here is about ONE decision: these attributes are Optional and NOT Computed.
// That is what makes a null configuration round-trip, and it is the thing a later
// "tidy-up" to match the workspace resource's Optional+Computed attributes would quietly
// undo -- after which neither lifetime could ever be unset once set.

func grantSchema(t *testing.T) schema.Schema {
	t.Helper()
	resp := &resource.SchemaResponse{}
	(&oidcGrantResource{}).Schema(context.Background(), resource.SchemaRequest{}, resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema: %v", resp.Diagnostics)
	}
	return resp.Schema
}

func TestTheLifetimesAreOptionalAndNotComputed(t *testing.T) {
	// The server stores exactly what is sent and echoes it verbatim INCLUDING null --
	// the default is resolved at the exchange, never written into the column -- so there
	// is no server-side value for Computed to carry. With Computed, an attribute removed
	// from the configuration plans as "known after apply" instead of null, which is how
	// a nullable attribute becomes impossible to clear.
	s := grantSchema(t)
	for _, name := range []string{"token_ttl_seconds", "token_max_ttl_seconds"} {
		attr, ok := s.Attributes[name]
		if !ok {
			t.Fatalf("%s is not on the schema", name)
		}
		if !attr.IsOptional() {
			t.Errorf("%s must be Optional", name)
		}
		if attr.IsComputed() {
			t.Errorf("%s must NOT be Computed — with Computed, removing it from the configuration plans as unknown rather than null and the attribute can never be cleared", name)
		}
		if attr.IsRequired() {
			t.Errorf("%s must not be Required — omitting it is how a grant inherits the deployment default", name)
		}
	}
}

func TestTheLifetimeDescriptionsStateWhatNullMeansAndThatAGrantOnlyNarrows(t *testing.T) {
	// These descriptions are the only account a practitioner gets of a three-tier
	// duration model, and a wrong one is worse than a missing one: someone who believes
	// a grant can extend a lifetime writes a value that is refused at apply time, and
	// someone who does not know null inherits reads an unset grant as having no limit.
	s := grantSchema(t)
	for name, want := range map[string][]string{
		"token_ttl_seconds":     {"seconds", "Omit to inherit", "one hour", "narrow"},
		"token_max_ttl_seconds": {"seconds", "Omit to inherit", "service_token_max_ttl_hours", "CLAMPED"},
	} {
		d := s.Attributes[name].GetDescription()
		for _, w := range want {
			if !strings.Contains(d, w) {
				t.Errorf("%s description does not mention %q: %s", name, w, d)
			}
		}
		// The unit was specified in HOURS first and changed before it shipped. An hours
		// claim left in the prose would describe a field that does not exist, and a
		// practitioner acting on it would set a lifetime 3600 times too short.
		//
		// The two legitimate mentions are STRIPPED before looking, rather than exempted
		// with a `!strings.Contains` guard: the config key is itself named in hours and
		// null on the default genuinely means one hour, so an exemption wide enough to
		// permit those also permits "Default lifetime, in hours" -- which is exactly the
		// claim this check exists to catch, and it passed under the guard's first form.
		bare := strings.ReplaceAll(d, "auth.service_token_max_ttl_hours", "")
		bare = strings.ReplaceAll(bare, "service_token_max_ttl_hours", "")
		bare = strings.ReplaceAll(bare, "one hour", "")
		if strings.Contains(bare, "hour") {
			t.Errorf("%s description talks about hours — the attribute is in SECONDS: %s", name, d)
		}
		if !strings.Contains(d, "in seconds") {
			t.Errorf("%s description does not say the unit outright: %s", name, d)
		}
	}
}

func TestSecondsFromMapsNullToInheritAndKeepsAValueExactly(t *testing.T) {
	// nil is "the configuration names none", which the SDK turns into an omitted
	// attribute on a create and an explicit JSON null on an update. A zero would be
	// neither: the write boundary refuses 0, so sending one turns an unset attribute
	// into a 422.
	if got := secondsFrom(types.Int64Null()); got != nil {
		t.Errorf("null: want nil, got %d", *got)
	}
	if got := secondsFrom(types.Int64Unknown()); got != nil {
		t.Errorf("unknown: want nil, got %d", *got)
	}
	got := secondsFrom(types.Int64Value(1800))
	if got == nil || *got != 1800 {
		t.Fatalf("1800: got %v", got)
	}
	// Verbatim, with no clamping or rounding of our own. The server refuses a value above
	// either ceiling with a 422 naming the field; coercing it into range here would store
	// something other than what was configured and fail the apply as inconsistent.
	for _, v := range []int64{1, 86400, 999999999} {
		if g := secondsFrom(types.Int64Value(v)); g == nil || *g != v {
			t.Errorf("%d was not passed through verbatim: %v", v, g)
		}
	}
}

// TestUpdateSendsBothLifetimesSoAnUnsetAttributeIsCleared reads the resource's own
// source, because there is no seam to drive Update through without a live server -- the
// same shape as any positional or call-site invariant here.
//
// It exists because this is the one mutation the behavioural tests above cannot see:
// drop the two fields from the UpdateOIDCGrantRequest literal and every other test still
// passes, while removing a lifetime from a configuration silently leaves the stored value
// standing. The next read returns it, the result disagrees with the plan, and the apply
// fails with "Provider produced inconsistent result after apply" -- at apply time, on
// somebody else's estate.
func TestUpdateSendsBothLifetimesSoAnUnsetAttributeIsCleared(t *testing.T) {
	src, err := os.ReadFile("resource.go")
	if err != nil {
		t.Fatalf("read resource.go: %v", err)
	}
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, "resource.go", src, 0)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}

	var update *ast.FuncDecl
	for _, d := range f.Decls {
		fn, ok := d.(*ast.FuncDecl)
		if ok && fn.Name.Name == "Update" && fn.Recv != nil {
			update = fn
		}
	}
	if update == nil {
		t.Fatal("no Update method found — this gate reads it by name and must be taught the new one")
	}

	// The UpdateOIDCGrantRequest literal inside Update, and the keys it sets. Read off
	// the composite literal rather than the whole function's text: a mention in a
	// comment, or a value computed and then dropped, would satisfy a substring search
	// while sending nothing. P2's mutation did precisely that -- it kept `ttl` and
	// `maxTTL` alive with a blank assignment.
	keys := map[string]bool{}
	ast.Inspect(update, func(n ast.Node) bool {
		lit, ok := n.(*ast.CompositeLit)
		if !ok {
			return true
		}
		sel, ok := lit.Type.(*ast.SelectorExpr)
		if !ok || sel.Sel.Name != "UpdateOIDCGrantRequest" {
			return true
		}
		for _, el := range lit.Elts {
			if kv, ok := el.(*ast.KeyValueExpr); ok {
				if id, ok := kv.Key.(*ast.Ident); ok {
					keys[id.Name] = true
				}
			}
		}
		return true
	})
	if len(keys) == 0 {
		t.Fatal("no UpdateOIDCGrantRequest literal found in Update — teach this gate the new shape, do NOT relax it")
	}
	for _, want := range []string{"TokenTTLSeconds", "TokenMaxTTLSeconds"} {
		if !keys[want] {
			t.Errorf("Update does not send %s. It must be sent on EVERY update, even when null: "+
				"this resource sends its whole desired state, so an attribute removed from the "+
				"configuration has to reach the server as an explicit null or it is never cleared", want)
		}
	}
}
