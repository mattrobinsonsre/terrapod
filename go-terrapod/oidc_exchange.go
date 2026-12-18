package terrapod

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"time"
)

// ExchangeOptions is the input to ExchangeOIDCToken.
type ExchangeOptions struct {
	// BaseURL is the Terrapod base URL. Required.
	BaseURL string

	// Token is the OIDC token the caller's own platform minted for it. Required,
	// and it is the CREDENTIAL -- the request carries no Authorization header.
	Token string

	// Grant names the grant being assumed. Required, as `RoleArn` is to AWS's
	// AssumeRoleWithWebIdentity and `role=` is to Vault's JWT login. Naming it
	// selects among the grants the token already satisfies and can never widen
	// what it reaches, so requiring it costs a caller nothing and removes the
	// question of what happens when two grants match.
	Grant string

	// DurationSeconds is how long the minted token should last. Optional: absent
	// takes the grant's default. A value above the grant's maximum is CLAMPED
	// rather than refused, so a caller cannot learn the ceiling from a refusal --
	// read ExchangedToken.ExpiresAt to see what was actually issued.
	DurationSeconds int

	// AllowInsecureTransport, SkipTLSVerify, HTTPClient, UserAgent and MaxRetries
	// behave exactly as they do on Options; the exchange goes through the same
	// constructor so it inherits the same transport protections.
	AllowInsecureTransport bool
	SkipTLSVerify          bool
	UserAgent              string
	MaxRetries             int
	HTTPClient             *http.Client
}

// ExchangedToken is what the exchange returns.
type ExchangedToken struct {
	// Token is the raw Terrapod API token, returned ONCE.
	Token string
	// ExpiresAt is when it expires. This is the only place a caller learns the
	// lifetime it actually got, which matters because a requested duration above
	// the grant's maximum is silently clamped.
	ExpiresAt time.Time
	// Roles are exactly what the token carries -- the whole of its authority,
	// never an addition to anything, because an exchanged token is detached and
	// its bearer holds no other Terrapod identity.
	Roles []string
	// Grant is the grant it was issued under, so a pipeline's own log records it.
	Grant string
	// ID is the token's id, for correlating with the audit trail.
	ID string
}

// ExchangeOIDCToken trades an OIDC token the caller's own platform minted for a
// short-lived Terrapod API token (#2782).
//
// A package-level FUNCTION rather than a method, and that is the whole shape of
// it: this is the one call that precedes having a Terrapod credential, so there
// is no Client to hang it off. `NewClient` requires a token by design, and
// relaxing that guard so this could be a method would weaken it for every other
// call in the SDK.
//
// Every refusal from the server is one indistinguishable message, deliberately:
// a caller learns that the exchange failed and nothing about why -- not which
// issuers are declared, not whether a grant exists, not whether its conditions
// nearly matched. That is not unhelpfulness, it is that the endpoint is
// reachable unauthenticated, so a distinguishing error would be an enumeration
// oracle for the deployment's trust configuration. Do not try to improve the
// message here; the reason is in the API's log, where an operator can read it.
func ExchangeOIDCToken(ctx context.Context, opts ExchangeOptions) (*ExchangedToken, error) {
	if opts.Token == "" {
		return nil, errors.New("terrapod: the OIDC token is required — it is the credential")
	}
	if opts.Grant == "" {
		return nil, errors.New(
			"terrapod: Grant is required — name the grant being assumed, as AWS requires RoleArn",
		)
	}
	if opts.DurationSeconds < 0 {
		return nil, fmt.Errorf("terrapod: DurationSeconds must not be negative, got %d", opts.DurationSeconds)
	}

	c, err := newClient(Options{
		BaseURL:                opts.BaseURL,
		AllowInsecureTransport: opts.AllowInsecureTransport,
		SkipTLSVerify:          opts.SkipTLSVerify,
		UserAgent:              opts.UserAgent,
		MaxRetries:             opts.MaxRetries,
		HTTPClient:             opts.HTTPClient,
	})
	if err != nil {
		return nil, err
	}

	attrs := map[string]any{"token": opts.Token, "grant": opts.Grant}
	if opts.DurationSeconds > 0 {
		attrs["duration-seconds"] = opts.DurationSeconds
	}
	payload, err := json.Marshal(map[string]any{
		"data": map[string]any{"type": "oidc-exchange", "attributes": attrs},
	})
	if err != nil {
		return nil, err
	}

	// The SDK does NOT retry a POST by default -- `isIdempotent` excludes it,
	// because replaying one the server already processed risks a double-write.
	// This one is opted in explicitly, and the reasoning is on the field: a
	// refused exchange mints nothing, and a successful one whose response we
	// failed to read leaves a short-lived token nobody holds. Against that, not
	// retrying fails a pipeline step on a transient 502 at the moment it is
	// trying to obtain a credential, which is what the bounded-retry requirement
	// exists to prevent.
	c.retryUnsafeMethods = true
	data, err := c.Post(ctx, "/api/v1/auth/oidc-exchange", payload)
	if err != nil {
		return nil, err
	}

	r, err := ParseResource(data)
	if err != nil {
		return nil, err
	}
	out := &ExchangedToken{
		ID:    r.ID,
		Token: GetStringAttr(r, "token"),
		Grant: GetStringAttr(r, "grant"),
		Roles: GetListAttr(r, "roles"),
	}
	if out.Token == "" {
		// A 2xx carrying no token is not something a caller can act on, and
		// returning it would surface as an empty Authorization header several
		// calls later rather than here.
		return nil, errors.New("terrapod: the exchange returned no token")
	}
	if raw := GetStringAttr(r, "expires-at"); raw != "" {
		if t, perr := time.Parse(time.RFC3339, raw); perr == nil {
			out.ExpiresAt = t
		}
	}
	return out, nil
}
