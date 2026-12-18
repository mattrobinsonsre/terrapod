package terrapod

import (
	"context"
	"fmt"
	"net/url"
)

// OIDCGrant is a principal this deployment will mint a token for, under a trusted issuer
// (#2782) — the assumable half of inbound OIDC federation. A workload identity assumes a
// grant: one grant, one exchange, one short-lived API token carrying that grant's roles
// and no more.
//
// The nearest prior art is Vault's JWT auth ROLE, which binds claims and confers
// token_policies exactly as this binds Conditions and confers Roles. It is deliberately
// not called a policy: AWS and Vault agree that a role is the assumable thing and a
// policy is the permission unit, and Terrapod's Role already plays the part both of them
// call a policy.
//
// The issuer LIST is Helm configuration, because adding one is adding a root of trust. A
// grant under an already-trusted issuer is ordinary RBAC-governed data: it names a
// pipeline inside an organization the operator already chose to federate with.
//
// Issuer carries the NAME of a declared issuer (or the reserved "self"), never its URL —
// the URL is the chart's to change, and a grant pinning it would silently stop matching
// after a legitimate issuer migration. IssuerDeclared reports whether that name is still
// in the chart: a grant naming a departed issuer is kept and refused at the exchange,
// because removing an issuer IS the withdrawal of trust.
type OIDCGrant struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	Issuer string `json:"issuer"`
	// Conditions are claim equality checks, ALL of which must hold. Never empty: a
	// condition-free grant is "trust every identity this issuer will mint".
	Conditions map[string]string `json:"conditions,omitempty"`
	// Roles are what the exchanged token carries — the grant confers them, as a Vault
	// JWT role confers its token_policies. Not a narrowing of anything: an exchanged
	// token has no owner to be a subset of.
	Roles          []string `json:"roles,omitempty"`
	Description    string   `json:"description,omitempty"`
	Enabled        bool     `json:"enabled"`
	IssuerDeclared bool     `json:"issuer-declared"`
	// TokenTTLSeconds is the DEFAULT lifetime of the token an exchange under this
	// grant mints, and TokenMaxTTLSeconds is this grant's own ceiling on it. The
	// pair is Vault's `token_ttl` and `token_max_ttl`; AWS's equivalents are a fixed
	// one-hour default and the role's `MaxSessionDuration`.
	//
	// Both are nil where the grant names none. A nil default means one hour; a nil
	// maximum means the deployment's `auth.service_token_max_ttl_hours`. Neither is
	// resolved into the stored value, so lowering a deployment-wide setting moves
	// every grant that inherits it rather than only the ones written afterwards.
	//
	// A grant can only ever NARROW: the write boundary refuses a default above this
	// grant's maximum and a maximum above the platform's, and the exchange clamps
	// again, so a row written around the API cannot outlive the operator's ceiling.
	TokenTTLSeconds    *int64 `json:"token-ttl-seconds,omitempty"`
	TokenMaxTTLSeconds *int64 `json:"token-max-ttl-seconds,omitempty"`
	CreatedAt          string `json:"created-at,omitempty"`
	UpdatedAt          string `json:"updated-at,omitempty"`
	CreatedBy          string `json:"created-by,omitempty"`
	LastUsedAt         string `json:"last-used-at,omitempty"`
}

// DeclaredIssuer is an entry the chart declares under api.config.oidc_trust.issuers,
// which is what a grant's Issuer may name. Offered so a caller can present a choice
// rather than a free-text box: a free-text issuer is how a grant comes to name one that
// does not exist, passing validation when written and refusing at the exchange later.
type DeclaredIssuer struct {
	Name      string `json:"name"`
	IssuerURL string `json:"issuer-url"`
	Audience  string `json:"audience"`
	IsSelf    bool   `json:"is-self"`
}

// CreateOIDCGrantRequest is the input shape for CreateOIDCGrant.
type CreateOIDCGrantRequest struct {
	Name        string
	Issuer      string
	Conditions  map[string]string
	Roles       []string
	Description string
	// Enabled is sent explicitly on every create: the zero value of a bool cannot
	// express "unset", so a caller that wants a grant live must say so. The server
	// defaults an ABSENT enabled to true, which this request can never produce.
	Enabled bool
	// TokenTTLSeconds and TokenMaxTTLSeconds are the grant's default token lifetime
	// and its own ceiling, both in SECONDS, as both prior arts express them. nil
	// sends nothing, which the server reads as "inherit" -- one hour for the default
	// and the platform maximum for the ceiling.
	//
	// A single pointer is enough HERE, unlike on the update request: absent and
	// explicit null mean the same thing on a create, so there is no third state to
	// carry.
	TokenTTLSeconds    *int64
	TokenMaxTTLSeconds *int64
}

// UpdateOIDCGrantRequest patches a grant. Only non-nil fields are sent, so an untouched
// issuer that has since left the chart is tolerated — re-validating a stored value is how
// a row becomes uneditable, and an operator editing such a grant is most likely
// repointing or disabling it.
type UpdateOIDCGrantRequest struct {
	Issuer      *string
	Conditions  *map[string]string
	Roles       *[]string
	Description *string
	Enabled     *bool
	// TokenTTLSeconds and TokenMaxTTLSeconds carry THREE states, which is why they
	// are double pointers where every field above is a single one.
	//
	// On these two, "leave it alone" and "clear it back to inheriting" are different
	// acts and the server distinguishes them by PRESENCE: an omitted key leaves the
	// stored value standing, and an explicit JSON null clears it. A single pointer
	// can only express two of the three, so it would make clearing unreachable --
	// and clearing is the only way to hand a grant back to the deployment default
	// once it has named a lifetime of its own.
	//
	//	nil                     -- omit the attribute; the stored value stands
	//	&(*int64)(nil)          -- send JSON null; clear it back to inheriting
	//	&v where v = &seconds   -- send that many seconds
	//
	// A sentinel value was the alternative and is deliberately not used. 0 is
	// refused by the write boundary, so it is free to carry a meaning -- but
	// encoding presence in a value is precisely what the server's own write path
	// takes care to avoid ("`in attrs` rather than truthiness"), and a caller that
	// computed a duration of 0 would silently clear rather than be refused.
	TokenTTLSeconds    **int64
	TokenMaxTTLSeconds **int64
}

// CreateOIDCGrant registers a new grant.
func (c *Client) CreateOIDCGrant(ctx context.Context, req CreateOIDCGrantRequest) (*OIDCGrant, error) {
	attrs := map[string]any{
		"name":       req.Name,
		"issuer":     req.Issuer,
		"conditions": req.Conditions,
		"roles":      req.Roles,
		"enabled":    req.Enabled,
	}
	if req.Description != "" {
		attrs["description"] = req.Description
	}
	// Omitted rather than sent as null: the server reads both as "inherit", and
	// omitting keeps the request body describing only what the caller chose.
	if req.TokenTTLSeconds != nil {
		attrs["token-ttl-seconds"] = *req.TokenTTLSeconds
	}
	if req.TokenMaxTTLSeconds != nil {
		attrs["token-max-ttl-seconds"] = *req.TokenMaxTTLSeconds
	}
	body, err := MarshalResource("oidc-grants", attrs, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal create oidc-grant: %w", err)
	}
	data, err := c.Post(ctx, "/api/v1/oidc-grants", body)
	if err != nil {
		return nil, err
	}
	return parseOIDCGrant(data)
}

// GetOIDCGrant reads a grant by id.
func (c *Client) GetOIDCGrant(ctx context.Context, id string) (*OIDCGrant, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-grants/"+url.PathEscape(id))
	if err != nil {
		return nil, err
	}
	return parseOIDCGrant(data)
}

// ListOIDCGrants returns every grant.
func (c *Client) ListOIDCGrants(ctx context.Context) ([]OIDCGrant, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-grants")
	if err != nil {
		return nil, err
	}
	resources, err := ParseResourceList(data)
	if err != nil {
		return nil, err
	}
	out := make([]OIDCGrant, 0, len(resources))
	for i := range resources {
		out = append(out, *oidcGrantFromResource(&resources[i]))
	}
	return out, nil
}

// ListDeclaredOIDCIssuers returns the issuers the chart declares, plus "self" when this
// deployment publishes its own issuer.
func (c *Client) ListDeclaredOIDCIssuers(ctx context.Context) ([]DeclaredIssuer, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-grants/issuers")
	if err != nil {
		return nil, err
	}
	resources, err := ParseResourceList(data)
	if err != nil {
		return nil, err
	}
	out := make([]DeclaredIssuer, 0, len(resources))
	for i := range resources {
		r := &resources[i]
		out = append(out, DeclaredIssuer{
			Name:      GetStringAttr(r, "name"),
			IssuerURL: GetStringAttr(r, "issuer-url"),
			Audience:  GetStringAttr(r, "audience"),
			IsSelf:    GetBoolAttr(r, "is-self"),
		})
	}
	return out, nil
}

// UpdateOIDCGrant patches a grant.
func (c *Client) UpdateOIDCGrant(ctx context.Context, id string, req UpdateOIDCGrantRequest) (*OIDCGrant, error) {
	attrs := map[string]any{}
	if req.Issuer != nil {
		attrs["issuer"] = *req.Issuer
	}
	if req.Conditions != nil {
		attrs["conditions"] = *req.Conditions
	}
	if req.Roles != nil {
		attrs["roles"] = *req.Roles
	}
	if req.Description != nil {
		attrs["description"] = *req.Description
	}
	if req.Enabled != nil {
		attrs["enabled"] = *req.Enabled
	}
	// The outer pointer decides whether the attribute travels at all; the inner one
	// decides whether it travels as a number or as JSON null. Assigning the inner
	// pointer straight into the map is what produces the null: a nil *int64 inside
	// an `any` marshals to `null`, which is the server's clear signal.
	if req.TokenTTLSeconds != nil {
		attrs["token-ttl-seconds"] = *req.TokenTTLSeconds
	}
	if req.TokenMaxTTLSeconds != nil {
		attrs["token-max-ttl-seconds"] = *req.TokenMaxTTLSeconds
	}
	body, err := MarshalResource("oidc-grants", attrs, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal update oidc-grant: %w", err)
	}
	data, err := c.Patch(ctx, "/api/v1/oidc-grants/"+url.PathEscape(id), body)
	if err != nil {
		return nil, err
	}
	return parseOIDCGrant(data)
}

// DeleteOIDCGrant removes a grant, withdrawing it. The roles it referenced are untouched
// — the reference direction is grant -> role, never the reverse.
func (c *Client) DeleteOIDCGrant(ctx context.Context, id string) error {
	return c.Delete(ctx, "/api/v1/oidc-grants/"+url.PathEscape(id))
}

// ── Internal helpers ─────────────────────────────────────────────────

func parseOIDCGrant(body []byte) (*OIDCGrant, error) {
	res, err := ParseResource(body)
	if err != nil {
		return nil, fmt.Errorf("parse oidc-grant response: %w", err)
	}
	return oidcGrantFromResource(res), nil
}

func oidcGrantFromResource(res *Resource) *OIDCGrant {
	return &OIDCGrant{
		ID:             res.ID,
		Name:           GetStringAttr(res, "name"),
		Issuer:         GetStringAttr(res, "issuer"),
		Conditions:     GetMapAttr(res, "conditions"),
		Roles:          GetListAttr(res, "roles"),
		Description:    GetStringAttr(res, "description"),
		Enabled:        GetBoolAttr(res, "enabled"),
		IssuerDeclared: GetBoolAttr(res, "issuer-declared"),
		// GetIntPtrAttr, not GetIntAttr: null means "inherit the deployment's
		// value" and 0 is a lifetime the write boundary refuses, so collapsing
		// null to 0 would report a grant as holding a value it cannot hold -- and
		// a consumer writing that back would be refused with a 422.
		TokenTTLSeconds:    GetIntPtrAttr(res, "token-ttl-seconds"),
		TokenMaxTTLSeconds: GetIntPtrAttr(res, "token-max-ttl-seconds"),
		CreatedAt:          GetStringAttr(res, "created-at"),
		UpdatedAt:          GetStringAttr(res, "updated-at"),
		CreatedBy:          GetStringAttr(res, "created-by"),
		LastUsedAt:         GetStringAttr(res, "last-used-at"),
	}
}
