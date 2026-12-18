package provider

import (
	"context"
	"sort"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/provider"
)

// The provider's OWN configuration block is pinned by nothing else: the schema
// golden records `resource …` and `data …` lines only, so adding, renaming or
// retyping a provider attribute changes no committed file and fails no gate
// (#2036). Operators write these by hand in `provider "terrapod" {}`, so a
// rename is as breaking as a resource attribute's and deserves the same ratchet.
//
// BLOCKS ARE COVERED HERE TOO, and that is a widening rather than an addition:
// this file's name says "attributes", and when `oidc_grant` arrived (#2782)
// every test in it passed -- because `Schema.Blocks` is a different map from
// `Schema.Attributes`, so a whole new piece of the provider's configuration
// surface was pinned by nothing while the gate named for pinning it stayed
// green. The subject is the provider configuration block, not the attribute map
// that happened to be the whole of it when this was written.
func providerSchemaAttrs(t *testing.T) map[string]provider.SchemaResponse {
	t.Helper()
	var resp provider.SchemaResponse
	New("test")().Schema(context.Background(), provider.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("provider schema: %v", resp.Diagnostics)
	}
	return map[string]provider.SchemaResponse{"": resp}
}

func TestTheProviderConfigurationBlockIsExactlyThese(t *testing.T) {
	resp := providerSchemaAttrs(t)[""]
	var got []string
	for name := range resp.Schema.Attributes {
		got = append(got, name)
	}
	sort.Strings(got)

	want := []string{
		"hostname", "oidc_duration", "oidc_grant", "oidc_token", "oidc_token_file",
		"skip_tls_verify", "token", "workspace",
	}
	if len(got) != len(want) {
		t.Fatalf("provider attributes changed: got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("provider attributes changed: got %v, want %v", got, want)
			break
		}
	}
}

// Every one of them must be Optional. The provider is configured entirely from
// the environment inside a run -- the runner exports TERRAPOD_HOSTNAME,
// TERRAPOD_TOKEN and TERRAPOD_WORKSPACE -- so a Required attribute here would
// make `provider "terrapod" {}` invalid and break the declared-inventory story
// outright, for every workspace at once.
func TestEveryProviderAttributeIsOptional(t *testing.T) {
	resp := providerSchemaAttrs(t)[""]
	for name, a := range resp.Schema.Attributes {
		if a.IsRequired() {
			t.Errorf("%q is Required, so `provider \"terrapod\" {}` cannot be written; "+
				"configure it from the environment instead", name)
		}
	}
}

// The two credentials are the only secrets and both must stay marked. Asserted
// here as well as in the sensitive policy test because this file is the one that
// enumerates the block, so a newly added secret-bearing attribute is caught by
// whichever runs.
//
// `oidc_token_file` is deliberately NOT marked: it is a path, and marking it
// would hide the one value a practitioner needs to read back when the file
// cannot be opened.
func TestOnlyTheCredentialsAreSensitive(t *testing.T) {
	secrets := map[string]bool{"token": true, "oidc_token": true}
	resp := providerSchemaAttrs(t)[""]
	for name, a := range resp.Schema.Attributes {
		if sensitive := a.IsSensitive(); sensitive != secrets[name] {
			t.Errorf("%q sensitive=%v, expected %v", name, sensitive, secrets[name])
		}
	}
}

// ── Blocks ───────────────────────────────────────────────────────────────────

// THE PROVIDER HAS NO BLOCKS, and that is a decision rather than an absence.
//
// `oidc_grant` was first written as a SingleNestedBlock, following AWS's
// `assume_role_with_web_identity`. A nested block becomes an OBJECT-TYPED entry
// in the bridged Pulumi schema, and Pulumi's C# generator then emits an
// unqualified reference to it -- `Terrapod.Terrapod.Config.Types.OidcGrant`
// from inside `namespace Terrapod.Terrapod`, where C# resolves the leading
// `Terrapod` to the INNER namespace and looks for a third one that does not
// exist. The .NET SDK could not compile, and the only fix on our side would
// have been renaming the C# root namespace, which breaks every C# consumer.
//
// So the four settings are flat attributes. If a block is ever added here,
// check what it does to `pulumi package gen-sdk --language dotnet` before
// believing the Go tests.
func TestTheProviderHasNoBlocks(t *testing.T) {
	blocks := providerSchemaAttrs(t)[""].Schema.Blocks
	if len(blocks) != 0 {
		var names []string
		for name := range blocks {
			names = append(names, name)
		}
		sort.Strings(names)
		t.Errorf("the provider schema gained block(s) %v — a nested block becomes an "+
			"object-typed Pulumi config entry, which the C# generator cannot reference; "+
			"generate the .NET SDK before accepting this", names)
	}
}
