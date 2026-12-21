package terrapod

import (
	"encoding/json"
	"fmt"
	"strings"
)

// Document is the JSON:API top-level wrapper. Every Terrapod response
// (single resource or list) is shaped as one of these. Data, Included,
// and Meta are kept as RawMessage so consumers can decode into
// resource-specific structs without a second deserialise pass.
type Document struct {
	Data     json.RawMessage `json:"data"`
	Included json.RawMessage `json:"included,omitempty"`
	Meta     json.RawMessage `json:"meta,omitempty"`
}

// Resource is one JSON:API resource object: id + type + attributes
// (decoded as RawMessage per-key so callers Get<Type>Attr them at
// read time) + optional relationships.
type Resource struct {
	ID            string                     `json:"id"`
	Type          string                     `json:"type"`
	Attributes    map[string]json.RawMessage `json:"attributes"`
	Relationships map[string]Relationship    `json:"relationships,omitempty"`
}

// Relationship is one to-one or to-many relationship slot.
type Relationship struct {
	Data json.RawMessage `json:"data"`
}

// RelationshipResource is the id+type pair inside a to-one
// relationship's Data.
type RelationshipResource struct {
	ID   string `json:"id"`
	Type string `json:"type"`
}

// ErrorResponse is the top-level shape of a JSON:API error body.
// Terrapod populates Errors on every 4xx + 5xx where the handler ran;
// transport errors (timeouts, refused connections) never produce one.
type ErrorResponse struct {
	Errors []ErrorObject `json:"errors"`
}

// ErrorObject is one JSON:API error. Status is the string form of
// the HTTP status (e.g. "422"); Title is the short category
// ("Unprocessable Entity"); Detail is the per-incident message
// — surface that one to operators.
type ErrorObject struct {
	Status string `json:"status"`
	Title  string `json:"title"`
	Detail string `json:"detail"`
}

// MarshalResource builds a JSON:API create-request body. Attributes
// are required; relationships are optional. Callers shape both as
// map[string]any with the JSON value the API expects for each key.
//
// Returns marshalled bytes ready to pass to Client.Post.
func MarshalResource(resourceType string, attributes map[string]any, relationships map[string]any) ([]byte, error) {
	data := map[string]any{
		"type":       resourceType,
		"attributes": attributes,
	}
	if relationships != nil {
		data["relationships"] = relationships
	}
	return json.Marshal(map[string]any{"data": data})
}

// MarshalResourceWithID builds an update-request body that carries
// the resource's id (some PATCH endpoints require it in the body
// even when it's in the URL path; safer to always include).
func MarshalResourceWithID(id, resourceType string, attributes map[string]any) ([]byte, error) {
	return MarshalResourceWithIDAndRels(id, resourceType, attributes, nil)
}

// MarshalResourceWithIDAndRels is like MarshalResourceWithID but also
// includes relationships in the body. Use when an update needs to
// reattach (e.g. moving a variable to a different variable set).
func MarshalResourceWithIDAndRels(id, resourceType string, attributes, relationships map[string]any) ([]byte, error) {
	return MarshalResourceWithOptions(id, resourceType, attributes, relationships, nil)
}

// MarshalResourceWithOptions marshals an update document and places `options`
// at the TOP LEVEL, beside `data` rather than inside `attributes`.
//
// A handful of routes take per-request options that are not fields of the
// resource — `propagate` and `dry_run` on an autodiscovery-rule update are the
// ones that exist today. They are read off the body's top level, so they cannot
// travel in `attributes` without being mistaken for rule fields.
//
// It lives here because building that document is the SDK's job: the provider
// is a typed wrapper and must not learn the wire format, which is what
// `MarshalResourceWithID` plus a hand-inserted key amounts to.
func MarshalResourceWithOptions(
	id, resourceType string,
	attributes, relationships, options map[string]any,
) ([]byte, error) {
	data := map[string]any{
		"id":         id,
		"type":       resourceType,
		"attributes": attributes,
	}
	if relationships != nil {
		data["relationships"] = relationships
	}
	doc := map[string]any{"data": data}
	for k, v := range options {
		// `data` is the document, never an option. Refusing rather than
		// overwriting, because silently replacing the payload with an option
		// would send an update that changes nothing and report success.
		if k == "data" {
			return nil, fmt.Errorf("marshal %s: %q is not a request option", resourceType, k)
		}
		doc[k] = v
	}
	return json.Marshal(doc)
}

// ParseResource decodes a JSON:API single-resource response into a
// *Resource. Returns nil + error on malformed input.
func ParseResource(body []byte) (*Resource, error) {
	var doc Document
	if err := json.Unmarshal(body, &doc); err != nil {
		return nil, err
	}
	var res Resource
	if err := json.Unmarshal(doc.Data, &res); err != nil {
		return nil, err
	}
	return &res, nil
}

// ParseResourceList decodes a JSON:API list response into a slice of
// Resource values. The order of the slice matches the order on the
// wire (Terrapod's list endpoints are typically pagination-ordered).
func ParseResourceList(body []byte) ([]Resource, error) {
	var doc Document
	if err := json.Unmarshal(body, &doc); err != nil {
		return nil, err
	}
	var resources []Resource
	if err := json.Unmarshal(doc.Data, &resources); err != nil {
		return nil, err
	}
	return resources, nil
}

// GetStringAttr returns a string-typed attribute from r, defaulting
// to empty when the key is absent or the value isn't a string.
// Errors are swallowed on purpose — the common-case caller doesn't
// want to handle them, and a missing-or-malformed attribute reads as
// zero-value consistently.
func GetStringAttr(r *Resource, key string) string {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return ""
	}
	return s
}

// GetStringPtrAttr returns a string-typed attribute from r, or nil where the
// attribute is absent or JSON null.
//
// Distinct from GetStringAttr, which collapses both of those to "". Reach for
// this one wherever the server uses null and "" to mean DIFFERENT things, so
// that collapsing them would corrupt the value rather than merely lose it. A
// workspace's `config-directory` is the case it was added for: null means the
// workspace has no configure operation at all and "" means the repository
// root, so a consumer that read null as "" and wrote it back would give every
// workspace a configure operation rooted at the top of its repository.
func GetStringPtrAttr(r *Resource, key string) *string {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return nil
	}
	return &s
}

// GetBoolAttr returns a bool-typed attribute from r.
func GetBoolAttr(r *Resource, key string) bool {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 {
		return false
	}
	var b bool
	if err := json.Unmarshal(raw, &b); err != nil {
		return false
	}
	return b
}

// GetBoolPtrAttr returns a bool-typed attribute from r, or nil where the
// attribute is absent or JSON null.
//
// The distinction matters where the server uses null to mean "does not apply to
// this row" rather than "false". A run's `pulumi-bind-plan` is null on every
// engine but Pulumi, and collapsing that to false would report a setting as
// switched off on a run that cannot have it at all.
func GetBoolPtrAttr(r *Resource, key string) *bool {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var b bool
	if err := json.Unmarshal(raw, &b); err != nil {
		return nil
	}
	return &b
}

// GetIntPtrAttr returns an int64-typed attribute from r, or nil where the
// attribute is absent or JSON null.
//
// The sibling of GetStringPtrAttr and GetBoolPtrAttr, for the same reason: where
// the server uses null to mean "inherit the deployment's value" rather than
// zero, collapsing the two loses the distinction the column exists to carry. An
// OIDC grant's `token-ttl-seconds` is the case it was added for -- null means
// the deployment default and the write boundary refuses 0 outright, so reading
// null as 0 would report a lifetime no grant can hold.
//
// Note GetIntAttr returns 0 for both, which is why a nullable integer must not
// be read through it. Reading one as "non-zero means set" is a near-miss that
// works only while 0 happens to be an illegal value.
func GetIntPtrAttr(r *Resource, key string) *int64 {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var n json.Number
	if err := json.Unmarshal(raw, &n); err != nil {
		return nil
	}
	i, err := n.Int64()
	if err != nil {
		return nil
	}
	return &i
}

// GetIntAttr returns an int64-typed attribute from r. Floats from
// the wire (Terrapod's API sometimes returns ints as JSON numbers
// without fractional parts) are coerced to int64.
func GetIntAttr(r *Resource, key string) int64 {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 {
		return 0
	}
	var n json.Number
	if err := json.Unmarshal(raw, &n); err != nil {
		return 0
	}
	i, err := n.Int64()
	if err != nil {
		return 0
	}
	return i
}

// GetFloat64Attr returns a float64-typed attribute from r.
func GetFloat64Attr(r *Resource, key string) float64 {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 {
		return 0
	}
	var f float64
	if err := json.Unmarshal(raw, &f); err != nil {
		return 0
	}
	return f
}

// GetMapAttr returns a map[string]string-typed attribute from r,
// returning nil when the value is absent OR JSON null. Useful for
// Terrapod's `labels` attribute on most resources.
func GetMapAttr(r *Resource, key string) map[string]string {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var m map[string]string
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil
	}
	return m
}

// GetStringListMapAttr returns a map[string][]string-typed attribute from r,
// returning nil when the value is absent OR JSON null.
//
// The generic name, for the several attributes that have this shape: an OIDC
// audience map, an inventory group's members, a group's children.
func GetStringListMapAttr(r *Resource, key string) map[string][]string {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var m map[string][]string
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil
	}
	return m
}

// GetAudienceMapAttr is GetStringListMapAttr under the name it was introduced
// with, kept for its existing callers.
//
// Terrapod's `oidc-audiences` shape (#1901): a provider configuration name
// (`aws`, or `aws.west` for one aliased configuration) to the audiences a run
// identity token for it is minted with. ALWAYS a list even for one entry,
// because a federation target's audience is one value and a list of several is
// a deliberate "these are interchangeable" statement.
func GetAudienceMapAttr(r *Resource, key string) map[string][]string {
	return GetStringListMapAttr(r, key)
}

// GetListAttr returns a []string-typed attribute from r, nil-safe.
func GetListAttr(r *Resource, key string) []string {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var l []string
	if err := json.Unmarshal(raw, &l); err != nil {
		return nil
	}
	return l
}

// GetAnsibleCollectionsAttr reads a declared collection list off a resource,
// nil-safe.
//
// A straight Unmarshal into the typed slice rather than walking
// GetObjectAttr's map[string]any: hand-walking is how a numeric field quietly
// becomes a float64, and a field nothing ever assigns is how `Inventory.Sources`
// shipped permanently nil with tests passing on both sides.
func GetAnsibleCollectionsAttr(r *Resource, key string) []AnsibleCollection {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var out []AnsibleCollection
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil
	}
	return out
}

// GetObjectAttr returns a nested-object attribute from r, nil-safe.
//
// Distinct from GetMapAttr, which flattens to map[string]string and so cannot
// carry a structure with nested values — a variable set's assignment rule, for
// instance, whose `labels` key is itself an object.
func GetObjectAttr(r *Resource, key string) map[string]any {
	raw, ok := r.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil
	}
	return m
}

// GetRelationshipID returns the id of a to-one relationship by name,
// or "" when the relationship is missing / null / unparsable.
func GetRelationshipID(r *Resource, name string) string {
	rel, ok := r.Relationships[name]
	if !ok || len(rel.Data) == 0 || string(rel.Data) == "null" {
		return ""
	}
	var rr RelationshipResource
	if err := json.Unmarshal(rel.Data, &rr); err != nil {
		return ""
	}
	return rr.ID
}

// ListMeta is the pagination shape Terrapod returns in the `meta`
// block of a JSON:API list response. Every list endpoint emits this
// shape; SDK list methods decode it via parseListMeta and surface the
// useful fields on their typed list-result struct (Workspaces.List
// returns WorkspaceList with CurrentPage/TotalPages/TotalCount).
type ListMeta struct {
	CurrentPage int `json:"current-page"`
	PageSize    int `json:"page-size"`
	TotalPages  int `json:"total-pages"`
	TotalCount  int `json:"total-count"`
}

// parseListMeta extracts pagination info from a JSON:API list
// response. Missing or unparsable meta returns zero-valued ListMeta
// with no error — callers proceed without pagination info rather than
// fail the whole list.
func parseListMeta(body []byte) (ListMeta, error) {
	var doc struct {
		Meta struct {
			Pagination ListMeta `json:"pagination"`
		} `json:"meta"`
	}
	if err := json.Unmarshal(body, &doc); err != nil {
		return ListMeta{}, err
	}
	return doc.Meta.Pagination, nil
}

// StripPrefix removes a typed-id prefix (e.g. "ws-abc123" → "abc123").
// Inverse of AddPrefix. Safe to call when the prefix is already absent.
func StripPrefix(id, prefix string) string {
	return strings.TrimPrefix(id, prefix)
}

// AddPrefix prepends a typed-id prefix if not already present.
// Idempotent.
func AddPrefix(id, prefix string) string {
	if strings.HasPrefix(id, prefix) {
		return id
	}
	return prefix + id
}
