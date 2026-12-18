package provider

import (
	"context"
	"fmt"
	"os"
	"strings"

	"github.com/hashicorp/terraform-plugin-framework/diag"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
)

// Environment fallbacks for `oidc_grant`, following the same rule as
// every provider attribute: an explicit value wins, the variable is the default.
//
// They exist because the values come from the surrounding job rather than from a
// person -- a pipeline template that sets these once can then carry an empty
// `oidc_grant {}` block, which is the shape most CI configuration wants.
const (
	envOIDCGrant     = "TERRAPOD_OIDC_GRANT"
	envOIDCToken     = "TERRAPOD_OIDC_TOKEN"      //nolint:gosec // a variable NAME, not a credential
	envOIDCTokenFile = "TERRAPOD_OIDC_TOKEN_FILE" //nolint:gosec // a variable NAME, not a credential
)

// exchangeForToken turns an `oidc_grant` block into a short-lived Terrapod API
// token by assuming the named grant (#2782).
//
// Every refusal the exchange itself can produce is ONE indistinguishable
// message, by design -- the endpoint is reachable unauthenticated, so
// distinguishing "no such issuer" from "no such grant" from "its conditions did
// not match" would be an enumeration oracle for the deployment's trust
// configuration. That is a deliberate property of the API and not something to
// work around here, so this function does not try to interpret the failure. What
// it adds instead is WHERE TO LOOK: the reason is in the API's own log, and the
// grant's `issuer-declared` flag is visible to an operator.
func exchangeForToken(
	ctx context.Context,
	hostname string,
	skipTLSVerify bool,
	config *terrapodProviderModel,
) (string, diag.Diagnostics) {
	var diags diag.Diagnostics

	grant := os.Getenv(envOIDCGrant)
	if !config.OIDCGrant.IsNull() {
		grant = config.OIDCGrant.ValueString()
	}
	if strings.TrimSpace(grant) == "" {
		diags.AddError(
			"`oidc_grant` needs a grant to assume",
			"Set `grant` as a provider attribute, or the "+envOIDCGrant+" environment variable.\n\n"+
				"Naming the grant is required rather than inferred: it selects among the grants the "+
				"presented token already satisfies, so it can only ever narrow what the exchanged "+
				"token reaches.",
		)
		return "", diags
	}

	token, diags2 := oidcTokenFromConfig(config)
	diags.Append(diags2...)
	if diags.HasError() {
		return "", diags
	}

	opts := terrapod.ExchangeOptions{
		BaseURL:       "https://" + hostname,
		Token:         token,
		Grant:         grant,
		SkipTLSVerify: skipTLSVerify,
	}
	if !config.OIDCDuration.IsNull() {
		opts.DurationSeconds = int(config.OIDCDuration.ValueInt64())
	}

	exchanged, err := terrapod.ExchangeOIDCToken(ctx, opts)
	if err != nil {
		diags.AddError(
			fmt.Sprintf("Could not assume the grant %q", grant),
			err.Error()+"\n\n"+
				"The exchange answers every refusal of a presented token with one message, "+
				"deliberately, because it is reachable without authentication — so this error "+
				"cannot say which part did not match.\n\n"+
				"Diagnose it from the deployment side rather than from here: check that the grant "+
				"exists and is enabled, that its `issuer-declared` flag is true (a false one means "+
				"the chart no longer declares that issuer, which IS the withdrawal of trust), and "+
				"that every claim it conditions on is present in this job's token with exactly the "+
				"value the grant names. The API's log records the reason.",
		)
		return "", diags
	}
	return exchanged.Token, diags
}

// oidcTokenFromBlock resolves the presented token from the block or the
// environment, refusing anything ambiguous.
//
// EXACTLY ONE source, and both directions are refused. Supplying neither cannot
// work; supplying both means one of them is silently unused, and which one would
// be an implementation detail a practitioner would then have to know.
func oidcTokenFromConfig(config *terrapodProviderModel) (string, diag.Diagnostics) {
	var diags diag.Diagnostics

	inline := os.Getenv(envOIDCToken)
	if !config.OIDCToken.IsNull() {
		inline = config.OIDCToken.ValueString()
	}
	path := os.Getenv(envOIDCTokenFile)
	if !config.OIDCTokenFile.IsNull() {
		path = config.OIDCTokenFile.ValueString()
	}

	inlineSet, pathSet := strings.TrimSpace(inline) != "", strings.TrimSpace(path) != ""
	switch {
	case inlineSet && pathSet:
		diags.AddError(
			"Both `token` and `token_file` are set in `oidc_grant`",
			"Only one can be used, so the other would silently do nothing.\n\n"+
				"Prefer `token_file` where the platform writes one: the token then never passes "+
				"through Terraform configuration or state.",
		)
		return "", diags
	case !inlineSet && !pathSet:
		diags.AddError(
			"`oidc_grant` has no OIDC token to present",
			"Set `token_file` (preferred — most CI platforms write the token to a file), or "+
				"`token`, or one of the "+envOIDCTokenFile+" / "+envOIDCToken+" environment "+
				"variables.",
		)
		return "", diags
	case pathSet:
		// #nosec G304,G703 — the path is the practitioner's own configuration, and a
		// Terraform configuration can already read any file the process can via
		// `file()`. There is no privilege boundary to cross here: the provider runs
		// as whoever ran `terraform apply`, and the value is theirs to choose.
		// Not restricted to a directory either: CI platforms write this file where
		// they like, so any allowlist we invented would refuse real usage.
		raw, err := os.ReadFile(path)
		if err != nil {
			// The path is named because it is the one thing here that is a
			// property of this job's filesystem rather than of the deployment,
			// so it is the one a practitioner can check immediately.
			diags.AddError(
				"Could not read the OIDC token file",
				fmt.Sprintf("%s\n\nThe path was %q. Most CI platforms write this file for the job "+
					"and export its path; check that this step runs with the permission to request "+
					"an OIDC token at all.", err.Error(), path),
			)
			return "", diags
		}
		// Trimmed because a trailing newline is what a file written by a shell
		// carries, and a JWT with one appended is not a JWT.
		return strings.TrimSpace(string(raw)), diags
	default:
		return strings.TrimSpace(inline), diags
	}
}

// oidcGrantRequested says whether the practitioner asked to assume a grant at
// all, which is what decides between the two credential paths.
//
// The ATTRIBUTE rather than the environment variable, deliberately: a pipeline
// that exports TERRAPOD_OIDC_GRANT for some steps and uses a static token in
// others would otherwise have the exchange forced on it by the ambient
// environment, which is the opposite of the precedence every other attribute
// follows. Setting the attribute is the decision; the variables only fill in
// its details once that decision is made.
func oidcGrantRequested(config *terrapodProviderModel) bool {
	return !config.OIDCGrant.IsNull()
}
