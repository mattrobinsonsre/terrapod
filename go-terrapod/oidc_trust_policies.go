package terrapod

import (
	"context"
	"fmt"
	"net/url"
)

// OIDCTrustPolicy is a principal this deployment will mint a token for, under a trusted
// issuer (#2782) — the grant half of inbound OIDC federation.
//
// The issuer LIST is Helm configuration, because adding one is adding a root of trust. A
// policy under an already-trusted issuer is ordinary RBAC-governed data: it names a
// pipeline inside an organization the operator already chose to federate with.
//
// Issuer carries the NAME of a declared issuer (or the reserved "self"), never its URL —
// the URL is the chart's to change, and a policy pinning it would silently stop matching
// after a legitimate issuer migration. IssuerDeclared reports whether that name is still
// in the chart: a policy naming a departed issuer is kept and refused at the exchange,
// because removing an issuer IS the withdrawal of trust.
type OIDCTrustPolicy struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	Issuer string `json:"issuer"`
	// Conditions are claim equality checks, ALL of which must hold. Never empty: a
	// condition-free policy is "trust every identity this issuer will mint".
	Conditions map[string]string `json:"conditions,omitempty"`
	// PinnedRoles is the exchanged token's ceiling, not an addition to anything.
	PinnedRoles    []string `json:"pinned-roles,omitempty"`
	Description    string   `json:"description,omitempty"`
	Enabled        bool     `json:"enabled"`
	IssuerDeclared bool     `json:"issuer-declared"`
	CreatedAt      string   `json:"created-at,omitempty"`
	UpdatedAt      string   `json:"updated-at,omitempty"`
	CreatedBy      string   `json:"created-by,omitempty"`
	LastUsedAt     string   `json:"last-used-at,omitempty"`
}

// DeclaredIssuer is an entry the chart declares under api.config.oidc_trust.issuers,
// which is what a policy's Issuer may name. Offered so a caller can present a choice
// rather than a free-text box: a free-text issuer is how a policy comes to name one that
// does not exist, passing validation when written and refusing at the exchange later.
type DeclaredIssuer struct {
	Name      string `json:"name"`
	IssuerURL string `json:"issuer-url"`
	Audience  string `json:"audience"`
	IsSelf    bool   `json:"is-self"`
}

// CreateOIDCTrustPolicyRequest is the input shape for CreateOIDCTrustPolicy.
type CreateOIDCTrustPolicyRequest struct {
	Name        string
	Issuer      string
	Conditions  map[string]string
	PinnedRoles []string
	Description string
	// Enabled defaults to true when the request is built with NewOIDCTrustPolicy; the
	// zero value of a bool cannot express "unset", so it is sent explicitly.
	Enabled bool
}

// UpdateOIDCTrustPolicyRequest patches a policy. Only non-nil fields are sent, so an
// untouched issuer that has since left the chart is tolerated — re-validating a stored
// value is how a row becomes uneditable, and an operator editing such a policy is most
// likely repointing or disabling it.
type UpdateOIDCTrustPolicyRequest struct {
	Issuer      *string
	Conditions  *map[string]string
	PinnedRoles *[]string
	Description *string
	Enabled     *bool
}

// CreateOIDCTrustPolicy registers a new trust policy.
func (c *Client) CreateOIDCTrustPolicy(ctx context.Context, req CreateOIDCTrustPolicyRequest) (*OIDCTrustPolicy, error) {
	attrs := map[string]any{
		"name":         req.Name,
		"issuer":       req.Issuer,
		"conditions":   req.Conditions,
		"pinned-roles": req.PinnedRoles,
		"enabled":      req.Enabled,
	}
	if req.Description != "" {
		attrs["description"] = req.Description
	}
	body, err := MarshalResource("oidc-trust-policies", attrs, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal create oidc-trust-policy: %w", err)
	}
	data, err := c.Post(ctx, "/api/v1/oidc-trust-policies", body)
	if err != nil {
		return nil, err
	}
	return parseOIDCTrustPolicy(data)
}

// GetOIDCTrustPolicy reads a policy by id.
func (c *Client) GetOIDCTrustPolicy(ctx context.Context, id string) (*OIDCTrustPolicy, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-trust-policies/"+url.PathEscape(id))
	if err != nil {
		return nil, err
	}
	return parseOIDCTrustPolicy(data)
}

// ListOIDCTrustPolicies returns every policy.
func (c *Client) ListOIDCTrustPolicies(ctx context.Context) ([]OIDCTrustPolicy, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-trust-policies")
	if err != nil {
		return nil, err
	}
	resources, err := ParseResourceList(data)
	if err != nil {
		return nil, err
	}
	out := make([]OIDCTrustPolicy, 0, len(resources))
	for i := range resources {
		out = append(out, *oidcTrustPolicyFromResource(&resources[i]))
	}
	return out, nil
}

// ListDeclaredOIDCIssuers returns the issuers the chart declares, plus "self" when this
// deployment publishes its own issuer.
func (c *Client) ListDeclaredOIDCIssuers(ctx context.Context) ([]DeclaredIssuer, error) {
	data, err := c.Get(ctx, "/api/v1/oidc-trust-policies/issuers")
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

// UpdateOIDCTrustPolicy patches a policy.
func (c *Client) UpdateOIDCTrustPolicy(ctx context.Context, id string, req UpdateOIDCTrustPolicyRequest) (*OIDCTrustPolicy, error) {
	attrs := map[string]any{}
	if req.Issuer != nil {
		attrs["issuer"] = *req.Issuer
	}
	if req.Conditions != nil {
		attrs["conditions"] = *req.Conditions
	}
	if req.PinnedRoles != nil {
		attrs["pinned-roles"] = *req.PinnedRoles
	}
	if req.Description != nil {
		attrs["description"] = *req.Description
	}
	if req.Enabled != nil {
		attrs["enabled"] = *req.Enabled
	}
	body, err := MarshalResource("oidc-trust-policies", attrs, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal update oidc-trust-policy: %w", err)
	}
	data, err := c.Patch(ctx, "/api/v1/oidc-trust-policies/"+url.PathEscape(id), body)
	if err != nil {
		return nil, err
	}
	return parseOIDCTrustPolicy(data)
}

// DeleteOIDCTrustPolicy removes a policy, withdrawing the grant. The roles it referenced
// are untouched — the reference direction is policy -> role, never the reverse.
func (c *Client) DeleteOIDCTrustPolicy(ctx context.Context, id string) error {
	return c.Delete(ctx, "/api/v1/oidc-trust-policies/"+url.PathEscape(id))
}

// ── Internal helpers ─────────────────────────────────────────────────

func parseOIDCTrustPolicy(body []byte) (*OIDCTrustPolicy, error) {
	res, err := ParseResource(body)
	if err != nil {
		return nil, fmt.Errorf("parse oidc-trust-policy response: %w", err)
	}
	return oidcTrustPolicyFromResource(res), nil
}

func oidcTrustPolicyFromResource(res *Resource) *OIDCTrustPolicy {
	return &OIDCTrustPolicy{
		ID:             res.ID,
		Name:           GetStringAttr(res, "name"),
		Issuer:         GetStringAttr(res, "issuer"),
		Conditions:     GetMapAttr(res, "conditions"),
		PinnedRoles:    GetListAttr(res, "pinned-roles"),
		Description:    GetStringAttr(res, "description"),
		Enabled:        GetBoolAttr(res, "enabled"),
		IssuerDeclared: GetBoolAttr(res, "issuer-declared"),
		CreatedAt:      GetStringAttr(res, "created-at"),
		UpdatedAt:      GetStringAttr(res, "updated-at"),
		CreatedBy:      GetStringAttr(res, "created-by"),
		LastUsedAt:     GetStringAttr(res, "last-used-at"),
	}
}
