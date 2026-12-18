package mcpserver

import (
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"strings"
	"testing"
)

// The two nullable token lifetimes on the grant tools (#2782).
//
// A grant names the DEFAULT lifetime of the token an exchange mints and its own CEILING
// on that lifetime -- Vault's `token_ttl` and `token_max_ttl`, AWS's fixed default and
// `MaxSessionDuration`. Both are in SECONDS and both are nullable, where null means
// inherit: one hour for the default, the deployment's `auth.service_token_max_ttl_hours`
// for the ceiling.
//
// This has its own file rather than a line in the catalogue golden because the golden
// freezes a tool's name, annotations and INPUT SCHEMA -- so a field and its description
// are pinned by regenerating it -- and freezes neither the tool-level `Description` nor
// whether the field is handed to the SDK request at all. A field declared on the input
// struct and never passed through is advertised, accepted, serialised into the schema and
// silently dropped: an agent would set a lifetime, get a 200 back, and the grant would be
// unchanged.
//
// And the descriptions carry more weight here than usual. An agent cannot sanity-check
// prose, so a wrong one is worse than a missing field: told the unit is hours it sets a
// lifetime 3600 times too short; told a grant can extend a lifetime it writes a value the
// server refuses; not told that 0 clears, it has no way to undo a per-grant lifetime at
// all, because omitting the field leaves the stored value standing.

var grantLifetimeFields = []string{"token_ttl_seconds", "token_max_ttl_seconds"}

func grantToolSchema(t *testing.T, tool string) map[string]struct {
	Description string `json:"description"`
} {
	t.Helper()
	schemas := liveInputSchemasByName(t)
	raw, ok := schemas[tool]
	if !ok {
		t.Fatalf("%s is not registered", tool)
	}
	var schema struct {
		Properties map[string]struct {
			Description string `json:"description"`
		} `json:"properties"`
	}
	if err := json.Unmarshal(raw, &schema); err != nil {
		t.Fatalf("decode %s schema: %v", tool, err)
	}
	return schema.Properties
}

// retiredUnitClaim reports whether desc still describes the field in HOURS.
//
// The two legitimate mentions are STRIPPED before looking rather than exempted with a
// `!strings.Contains` guard: the deployment setting is itself named in hours, and null on
// the default genuinely means one hour, so an exemption wide enough to permit those also
// permits "DEFAULT lifetime in HOURS" -- which is precisely the claim this exists to
// catch. The field was specified in hours first and changed before it shipped.
func retiredUnitClaim(desc string) bool {
	// Lowercased BEFORE stripping, not after. These descriptions shout the load-bearing
	// clauses in capitals ("OMIT TO INHERIT ONE HOUR"), so case-sensitive stripping
	// leaves the legitimate mention standing and the matcher reports a correct
	// description as carrying the retired unit -- which is how a gate comes to be
	// weakened to make a true finding go away.
	bare := strings.ToLower(desc)
	bare = strings.ReplaceAll(bare, "auth.service_token_max_ttl_hours", "")
	bare = strings.ReplaceAll(bare, "service_token_max_ttl_hours", "")
	bare = strings.ReplaceAll(bare, "one hour", "")
	return strings.Contains(bare, "hour")
}

func TestRetiredUnitClaimIgnoresOnlyTheTwoLegitimateMentions(t *testing.T) {
	// The matcher's own fixtures, asserted independently of what the descriptions happen
	// to contain. A tree mutation cannot isolate this clause -- both legitimate mentions
	// appear in the real prose, so a weakening stays satisfied by them and tells you
	// nothing.
	for _, tc := range []struct {
		desc string
		want bool
	}{
		{"DEFAULT lifetime in SECONDS. Omit to inherit one hour. Capped by auth.service_token_max_ttl_hours", false},
		{"ceiling in SECONDS; omit to inherit the deployment's auth.service_token_max_ttl_hours", false},
		// The whole point: a real hours claim, sitting beside both exempt phrases.
		{"DEFAULT lifetime in HOURS. Omit to inherit one hour. Capped by auth.service_token_max_ttl_hours", true},
		{"lifetime in hours of the minted token", true},
		{"expires after 4 hours", true},
		{"nothing about units at all", false},
		// Capitalised, which is how the real descriptions are written. A case-sensitive
		// stripper reports both of these wrongly -- the first as a false finding and, by
		// whatever is then done to silence it, the second as a false pass.
		{"DEFAULT lifetime in SECONDS. OMIT TO INHERIT ONE HOUR.", false},
		{"DEFAULT lifetime in HOURS. OMIT TO INHERIT ONE HOUR.", true},
	} {
		if got := retiredUnitClaim(tc.desc); got != tc.want {
			t.Errorf("retiredUnitClaim(%q) = %v, want %v", tc.desc, got, tc.want)
		}
	}
}

func TestBothLifetimesAreOfferedOnBothGrantTools(t *testing.T) {
	// Offered on BOTH, or an agent can set a lifetime at creation and never change it --
	// and this server is not an authorization boundary, so withholding the field from
	// the update tool protects nobody and only leaves that asymmetry.
	for _, tool := range []string{"terrapod_oidc_grant_create", "terrapod_oidc_grant_update"} {
		props := grantToolSchema(t, tool)
		for _, f := range grantLifetimeFields {
			prop, ok := props[f]
			if !ok {
				t.Fatalf("%s does not offer %s", tool, f)
			}
			if !strings.Contains(strings.ToUpper(prop.Description), "SECONDS") {
				t.Errorf("%s/%s: the description does not name the unit. An agent told the "+
					"wrong unit sets a lifetime 3600 times out", tool, f)
			}
			if retiredUnitClaim(prop.Description) {
				t.Errorf("%s/%s: the description still describes the field in HOURS — it is "+
					"in SECONDS: %s", tool, f, prop.Description)
			}
		}
	}
}

func TestTheCreateToolSaysWhatOmittingALifetimeInherits(t *testing.T) {
	// Null is the common case -- most grants name no lifetime at all -- so what omission
	// MEANS is the single most load-bearing sentence here. An agent that does not know
	// reads an unset grant as having no limit.
	props := grantToolSchema(t, "terrapod_oidc_grant_create")
	if d := props["token_ttl_seconds"].Description; !strings.Contains(d, "ONE HOUR") {
		t.Errorf("token_ttl_seconds does not say omitting it inherits one hour: %s", d)
	}
	if d := props["token_max_ttl_seconds"].Description; !strings.Contains(d, "INHERIT") {
		t.Errorf("token_max_ttl_seconds does not say omitting it inherits the deployment maximum: %s", d)
	}
	// A grant can only ever narrow. Without this an agent writes a value above the
	// ceiling and is refused at apply time, having told the user it would work.
	if d := props["token_ttl_seconds"].Description; !strings.Contains(d, "NEVER EXTEND") {
		t.Errorf("token_ttl_seconds does not say a grant can only shorten: %s", d)
	}
}

func TestTheUpdateToolSaysHowToClearALifetime(t *testing.T) {
	// The three-state field, and the one thing the SDK's own shape cannot carry into a
	// tool schema: omitted leaves the stored value standing, so without an explicit
	// clear signal there is NO way to hand a grant back to the deployment default once it
	// has named a lifetime. 0 is it, and an agent only knows that if the schema says so.
	props := grantToolSchema(t, "terrapod_oidc_grant_update")
	for _, f := range grantLifetimeFields {
		d := props[f].Description
		if !strings.Contains(d, "OMIT TO LEAVE UNCHANGED") {
			t.Errorf("%s does not say omitting it leaves the stored value alone: %s", f, d)
		}
		if !strings.Contains(d, "SEND 0 TO CLEAR") {
			t.Errorf("%s does not name the clear signal. Omitting leaves the value standing, "+
				"so with no clear signal documented a per-grant lifetime can never be "+
				"undone through this tool: %s", f, d)
		}
	}
}

func TestTheClampIsDescribedRatherThanLeftAsARefusal(t *testing.T) {
	// A deliberate divergence from AWS, which REFUSES a DurationSeconds above the role's
	// MaxSessionDuration. We clamp, because the exchange answers every refusal with one
	// indistinguishable message and refusing a long request would tell an unauthenticated
	// caller what the ceiling is. An agent told "refused" would warn a user off a request
	// that in fact succeeds with a shorter token.
	for _, tool := range []string{"terrapod_oidc_grant_create", "terrapod_oidc_grant_update"} {
		d := grantToolSchema(t, tool)["token_max_ttl_seconds"].Description
		if !strings.Contains(strings.ToUpper(d), "CLAMPED") {
			t.Errorf("%s/token_max_ttl_seconds does not say a longer requested duration is "+
				"CLAMPED rather than refused: %s", tool, d)
		}
	}
}

func TestTheToolLevelDescriptionsCoverTheLifetimes(t *testing.T) {
	// The half the catalogue golden does not freeze, and the half an agent reads first.
	tools := liveToolsByName(t)
	create, ok := tools["terrapod_oidc_grant_create"]
	if !ok {
		t.Fatal("terrapod_oidc_grant_create is not registered")
	}
	for _, want := range []string{"SECONDS", "token_ttl_seconds", "token_max_ttl_seconds"} {
		if !strings.Contains(create, want) {
			t.Errorf("the create tool's own description does not mention %q: %s", want, create)
		}
	}
	update := tools["terrapod_oidc_grant_update"]
	for _, want := range []string{"SECONDS", "CLEARS"} {
		if !strings.Contains(strings.ToUpper(update), strings.ToUpper(want)) {
			t.Errorf("the update tool's own description does not mention %q: %s", want, update)
		}
	}
}

func TestLifetimeUpdateMapsZeroToAnExplicitNull(t *testing.T) {
	// The translation itself, driven directly. Three states, and the middle one is the
	// reason this function exists.
	if got := lifetimeUpdate(nil); got != nil {
		t.Error("nil must omit the attribute, so that an untouched lifetime is left alone")
	}

	zero := int64(0)
	cleared := lifetimeUpdate(&zero)
	if cleared == nil {
		t.Fatal("0 must SEND the attribute — omitting it leaves the stored value standing, which is the opposite of clearing")
	}
	if *cleared != nil {
		t.Errorf("0 must send JSON null, got a pointer to %d", **cleared)
	}

	// A real value passes through verbatim, with no clamping of our own: the server
	// refuses anything above the grant's or the deployment's ceiling with a 422 naming
	// the field, and coercing it into range here would store something other than what
	// the agent asked for and report success.
	for _, v := range []int64{1, 1800, 86400} {
		n := v
		got := lifetimeUpdate(&n)
		if got == nil || *got == nil {
			t.Fatalf("%d: want a pointer to a pointer to %d, got %v", v, v, got)
		}
		if **got != v {
			t.Errorf("%d was not passed through verbatim: got %d", v, **got)
		}
	}
}

// TestBothLifetimesReachTheSDKRequest follows the link the catalogue cannot: each field
// must be handed to the go-terrapod request literal, read off `in`, on BOTH handlers.
func TestBothLifetimesReachTheSDKRequest(t *testing.T) {
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "act.go", nil, 0)
	if err != nil {
		t.Fatalf("parse act.go: %v", err)
	}

	// Keys set on each request literal, read off the composite literal rather than the
	// file's text: a mention in a comment, or a value computed and then discarded, would
	// satisfy a substring search while sending nothing.
	seen := map[string]map[string]bool{}
	ast.Inspect(file, func(n ast.Node) bool {
		lit, ok := n.(*ast.CompositeLit)
		if !ok {
			return true
		}
		sel, ok := lit.Type.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		name := sel.Sel.Name
		if name != "CreateOIDCGrantRequest" && name != "UpdateOIDCGrantRequest" {
			return true
		}
		if seen[name] == nil {
			seen[name] = map[string]bool{}
		}
		for _, el := range lit.Elts {
			if kv, ok := el.(*ast.KeyValueExpr); ok {
				if id, ok := kv.Key.(*ast.Ident); ok {
					seen[name][id.Name] = true
				}
			}
		}
		return true
	})

	for _, req := range []string{"CreateOIDCGrantRequest", "UpdateOIDCGrantRequest"} {
		if len(seen[req]) == 0 {
			t.Fatalf("no %s literal found in act.go — teach this gate the new shape, do NOT relax it", req)
		}
		for _, f := range []string{"TokenTTLSeconds", "TokenMaxTTLSeconds"} {
			if !seen[req][f] {
				t.Errorf("%s does not set %s, so the tool advertises a field it silently "+
					"drops: an agent would set a lifetime, get a 200 back, and the grant "+
					"would be unchanged", req, f)
			}
		}
	}
}
