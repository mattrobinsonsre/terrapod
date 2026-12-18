package terrapod

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

func newGrantFixture(t *testing.T) (*Client, *[]byte, *[]string) {
	t.Helper()
	var lastBody []byte
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Body != nil {
			b, _ := io.ReadAll(r.Body)
			lastBody = b
			_ = r.Body.Close()
		}
		paths = append(paths, r.Method+" "+r.URL.Path)
		w.Header().Set("Content-Type", "application/vnd.api+json")
		const one = `{"data":{"id":"ogr-aaa","type":"oidc-grants","attributes":{
		  "name":"gh-publish","issuer":"gh","conditions":{"repository_id":"123"},
		  "roles":["publisher"],"enabled":true,"issuer-declared":true,
		  "token-ttl-seconds":1800,"token-max-ttl-seconds":7200,
		  "created-by":"a@example.com"}}}`
		switch {
		case r.URL.Path == "/api/v1/oidc-grants/issuers":
			_, _ = w.Write([]byte(`{"data":[
			  {"id":"gh","type":"declared-issuers","attributes":{"name":"gh","issuer-url":"https://token.actions.githubusercontent.com","audience":"https://tp.example","is-self":false}},
			  {"id":"self","type":"declared-issuers","attributes":{"name":"self","issuer-url":"https://tp.example","audience":"","is-self":true}}]}`))
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/oidc-grants":
			_, _ = w.Write([]byte(`{"data":[{"id":"ogr-aaa","type":"oidc-grants","attributes":{
			  "name":"gh-publish","issuer":"gh","conditions":{"repository_id":"123"},
			  "roles":["publisher"],"enabled":true,"issuer-declared":true,
			  "token-ttl-seconds":1800,"token-max-ttl-seconds":7200}},
			  {"id":"ogr-bbb","type":"oidc-grants","attributes":{
			  "name":"stale","issuer":"gone","conditions":{"sub":"x"},
			  "roles":["planner"],"enabled":true,"issuer-declared":false,
			  "token-ttl-seconds":null,"token-max-ttl-seconds":null}}]}`))
		case r.Method == http.MethodPost:
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(one))
		case r.Method == http.MethodDelete:
			w.WriteHeader(http.StatusNoContent)
		default:
			_, _ = w.Write([]byte(one))
		}
	}))
	t.Cleanup(srv.Close)
	c, err := NewClient(Options{BaseURL: srv.URL, Token: "t"})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	return c, &lastBody, &paths
}

func TestCreateOIDCGrantSendsEveryGrantField(t *testing.T) {
	c, body, _ := newGrantFixture(t)
	got, err := c.CreateOIDCGrant(context.Background(), CreateOIDCGrantRequest{
		Name:       "gh-publish",
		Issuer:     "gh",
		Conditions: map[string]string{"repository_id": "123"},
		Roles:      []string{"publisher"},
		Enabled:    true,
	})
	if err != nil {
		t.Fatalf("create: %v", err)
	}
	if got.ID != "ogr-aaa" || got.Issuer != "gh" {
		t.Fatalf("parsed wrong: %+v", got)
	}

	// Both halves of the grant must be on the wire. A request missing its conditions
	// would be refused; one missing its roles would be a grant that confers nothing.
	var sent struct {
		Data struct {
			Type       string         `json:"type"`
			Attributes map[string]any `json:"attributes"`
		} `json:"data"`
	}
	if err := json.Unmarshal(*body, &sent); err != nil {
		t.Fatalf("unmarshal sent body: %v", err)
	}
	if sent.Data.Type != "oidc-grants" {
		t.Errorf("wrong JSON:API type on the wire: %q", sent.Data.Type)
	}
	for _, k := range []string{"name", "issuer", "conditions", "roles", "enabled"} {
		if _, ok := sent.Data.Attributes[k]; !ok {
			t.Errorf("attribute %q missing from the request body", k)
		}
	}
	// The old spelling must not be sent: `pinned-roles` is a live, unrelated attribute
	// on /tokens and /vcs-identity-links, so a stray one here would be accepted by a
	// server that ignores unknown attributes and the grant would confer nothing.
	if _, ok := sent.Data.Attributes["pinned-roles"]; ok {
		t.Error("pinned-roles was sent — the grant attribute is `roles`")
	}
}

func TestOIDCGrantParsesIssuerDeclared(t *testing.T) {
	// The flag an operator needs to see which grants are inert, without diffing the
	// row against their values file.
	c, _, _ := newGrantFixture(t)
	list, err := c.ListOIDCGrants(context.Background())
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if len(list) != 2 {
		t.Fatalf("want 2, got %d", len(list))
	}
	if !list[0].IssuerDeclared || list[1].IssuerDeclared {
		t.Errorf("issuer-declared not parsed: %v / %v", list[0].IssuerDeclared, list[1].IssuerDeclared)
	}
	if list[0].Conditions["repository_id"] != "123" {
		t.Errorf("conditions not parsed: %v", list[0].Conditions)
	}
	if len(list[0].Roles) != 1 || list[0].Roles[0] != "publisher" {
		t.Errorf("roles not parsed: %v", list[0].Roles)
	}
}

func TestUpdateOIDCGrantSendsOnlyWhatWasSet(t *testing.T) {
	// An untouched issuer must not be sent, or the server would hold it to the live
	// config and a grant naming a departed issuer would become uneditable (#316).
	c, body, _ := newGrantFixture(t)
	enabled := false
	if _, err := c.UpdateOIDCGrant(context.Background(), "ogr-aaa",
		UpdateOIDCGrantRequest{Enabled: &enabled}); err != nil {
		t.Fatalf("update: %v", err)
	}
	var sent struct {
		Data struct {
			Attributes map[string]any `json:"attributes"`
		} `json:"data"`
	}
	if err := json.Unmarshal(*body, &sent); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if _, ok := sent.Data.Attributes["issuer"]; ok {
		t.Error("issuer was sent although it was not set — that makes a departed-issuer grant uneditable")
	}
	if v, ok := sent.Data.Attributes["enabled"]; !ok || v != false {
		t.Errorf("enabled=false not sent: %v", sent.Data.Attributes)
	}
}

func TestUpdateOIDCGrantSendsRolesUnderTheGrantSpelling(t *testing.T) {
	// The patch path has its own attribute map, so it can drift from create's.
	c, body, _ := newGrantFixture(t)
	roles := []string{"planner"}
	if _, err := c.UpdateOIDCGrant(context.Background(), "ogr-aaa",
		UpdateOIDCGrantRequest{Roles: &roles}); err != nil {
		t.Fatalf("update: %v", err)
	}
	var sent struct {
		Data struct {
			Attributes map[string]any `json:"attributes"`
		} `json:"data"`
	}
	if err := json.Unmarshal(*body, &sent); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if _, ok := sent.Data.Attributes["roles"]; !ok {
		t.Errorf("roles not sent: %v", sent.Data.Attributes)
	}
	if _, ok := sent.Data.Attributes["pinned-roles"]; ok {
		t.Error("pinned-roles was sent — the grant attribute is `roles`")
	}
}

func TestListDeclaredOIDCIssuersReportsSelf(t *testing.T) {
	c, _, paths := newGrantFixture(t)
	got, err := c.ListDeclaredOIDCIssuers(context.Background())
	if err != nil {
		t.Fatalf("issuers: %v", err)
	}
	if len(got) != 2 || got[0].Name != "gh" || !got[1].IsSelf {
		t.Fatalf("parsed wrong: %+v", got)
	}
	if got[0].IssuerURL == "" {
		t.Error("issuer-url not parsed — a caller offering a picker needs it")
	}
	// The issuers route hangs off the grants collection, so a stale prefix here would
	// 404 against a server that has only ever served /oidc-grants.
	if len(*paths) != 1 || (*paths)[0] != "GET /api/v1/oidc-grants/issuers" {
		t.Fatalf("wrong path: %v", *paths)
	}
}

// TestEveryOIDCGrantCallHitsTheGrantsCollection pins the PATH of every verb, not just
// delete's. The fixture answers an unmatched request from its default branch, so a create,
// show or patch left on the retired /oidc-trust-policies collection parses its reply
// perfectly and asserts nothing — which is exactly the defect a rename ships.
func TestEveryOIDCGrantCallHitsTheGrantsCollection(t *testing.T) {
	c, _, paths := newGrantFixture(t)
	ctx := context.Background()
	if _, err := c.CreateOIDCGrant(ctx, CreateOIDCGrantRequest{Name: "gh-publish"}); err != nil {
		t.Fatalf("create: %v", err)
	}
	if _, err := c.GetOIDCGrant(ctx, "ogr-aaa"); err != nil {
		t.Fatalf("get: %v", err)
	}
	if _, err := c.ListOIDCGrants(ctx); err != nil {
		t.Fatalf("list: %v", err)
	}
	if _, err := c.ListDeclaredOIDCIssuers(ctx); err != nil {
		t.Fatalf("issuers: %v", err)
	}
	enabled := true
	if _, err := c.UpdateOIDCGrant(ctx, "ogr-aaa", UpdateOIDCGrantRequest{Enabled: &enabled}); err != nil {
		t.Fatalf("update: %v", err)
	}
	if err := c.DeleteOIDCGrant(ctx, "ogr-aaa"); err != nil {
		t.Fatalf("delete: %v", err)
	}
	want := []string{
		"POST /api/v1/oidc-grants",
		"GET /api/v1/oidc-grants/ogr-aaa",
		"GET /api/v1/oidc-grants",
		"GET /api/v1/oidc-grants/issuers",
		"PATCH /api/v1/oidc-grants/ogr-aaa",
		"DELETE /api/v1/oidc-grants/ogr-aaa",
	}
	if len(*paths) != len(want) {
		t.Fatalf("want %d requests, got %d: %v", len(want), len(*paths), *paths)
	}
	for i, w := range want {
		if (*paths)[i] != w {
			t.Errorf("request %d: want %q, got %q", i, w, (*paths)[i])
		}
	}
}

func TestDeleteOIDCGrantHitsTheRightPath(t *testing.T) {
	c, _, paths := newGrantFixture(t)
	if err := c.DeleteOIDCGrant(context.Background(), "ogr-aaa"); err != nil {
		t.Fatalf("delete: %v", err)
	}
	if len(*paths) != 1 || (*paths)[0] != "DELETE /api/v1/oidc-grants/ogr-aaa" {
		t.Fatalf("wrong path: %v", *paths)
	}
}

// ── token-ttl-seconds / token-max-ttl-seconds (#2782) ────────────────
//
// A grant may name the DEFAULT lifetime of the token it mints and its own CEILING on
// that lifetime, mirroring Vault's `token_ttl` / `token_max_ttl` pair. Both are
// nullable and null means inherit -- one hour for the default, the platform maximum
// for the ceiling -- so every test below is about the difference between a value, an
// absent key and an explicit null, which is the whole of what these fields carry.

func TestCreateOIDCGrantSendsBothLifetimesInSeconds(t *testing.T) {
	c, body, _ := newGrantFixture(t)
	ttl, maxTTL := int64(1800), int64(7200)
	if _, err := c.CreateOIDCGrant(context.Background(), CreateOIDCGrantRequest{
		Name:               "gh-publish",
		Issuer:             "gh",
		Conditions:         map[string]string{"repository_id": "123"},
		Roles:              []string{"publisher"},
		Enabled:            true,
		TokenTTLSeconds:    &ttl,
		TokenMaxTTLSeconds: &maxTTL,
	}); err != nil {
		t.Fatalf("create: %v", err)
	}
	attrs := sentAttrs(t, *body)
	for k, want := range map[string]float64{
		"token-ttl-seconds":     1800,
		"token-max-ttl-seconds": 7200,
	} {
		v, ok := attrs[k]
		if !ok {
			t.Fatalf("attribute %q missing from the request body", k)
		}
		if v != want {
			t.Errorf("%s = %v, want %v", k, v, want)
		}
	}
	// SECONDS, not hours. The field was specified in hours first and changed before it
	// shipped, so an hours spelling on the wire would be silently accepted by a server
	// that ignores unknown attributes and the grant would inherit the default instead
	// of taking the lifetime the caller asked for.
	for _, k := range []string{"token-ttl-hours", "token-max-ttl-hours"} {
		if _, ok := attrs[k]; ok {
			t.Errorf("%s was sent — the attributes are in SECONDS", k)
		}
	}
}

func TestCreateOIDCGrantOmitsAnUnsetLifetime(t *testing.T) {
	// nil must send NOTHING rather than a zero. 0 is refused by the write boundary, so
	// a zero on the wire would turn "inherit the default" into a 422.
	c, body, _ := newGrantFixture(t)
	if _, err := c.CreateOIDCGrant(context.Background(), CreateOIDCGrantRequest{
		Name: "gh-publish", Issuer: "gh", Enabled: true,
	}); err != nil {
		t.Fatalf("create: %v", err)
	}
	attrs := sentAttrs(t, *body)
	for _, k := range []string{"token-ttl-seconds", "token-max-ttl-seconds"} {
		if v, ok := attrs[k]; ok {
			t.Errorf("%s was sent as %v although it was unset", k, v)
		}
	}
}

func TestUpdateOIDCGrantSendsALifetimeValue(t *testing.T) {
	c, body, _ := newGrantFixture(t)
	ttl := int64(900)
	p := &ttl
	if _, err := c.UpdateOIDCGrant(context.Background(), "ogr-aaa",
		UpdateOIDCGrantRequest{TokenTTLSeconds: &p}); err != nil {
		t.Fatalf("update: %v", err)
	}
	attrs := sentAttrs(t, *body)
	if v, ok := attrs["token-ttl-seconds"]; !ok || v != float64(900) {
		t.Errorf("token-ttl-seconds = %v (present=%v), want 900", v, ok)
	}
	if _, ok := attrs["token-max-ttl-seconds"]; ok {
		t.Error("token-max-ttl-seconds was sent although only the default was set")
	}
}

func TestUpdateOIDCGrantClearsALifetimeWithExplicitNull(t *testing.T) {
	// The reason these fields are double pointers. Clearing is the ONLY way to hand a
	// grant back to the deployment default once it has named a lifetime of its own, and
	// the server distinguishes "clear" from "leave alone" by PRESENCE -- so the
	// attribute must be on the wire AND be null. A single pointer cannot express this
	// at all, which is the defect this shape exists to prevent.
	c, body, _ := newGrantFixture(t)
	var clear *int64 // nil: send JSON null
	if _, err := c.UpdateOIDCGrant(context.Background(), "ogr-aaa",
		UpdateOIDCGrantRequest{TokenTTLSeconds: &clear, TokenMaxTTLSeconds: &clear}); err != nil {
		t.Fatalf("update: %v", err)
	}
	// Read the RAW body, not the decoded map: `map[string]any` reports an absent key
	// and a null key as the same zero value on a bare lookup, so only the two-result
	// form distinguishes them -- and a reader that checked truthiness would pass here
	// with the attribute missing entirely.
	attrs := sentAttrs(t, *body)
	for _, k := range []string{"token-ttl-seconds", "token-max-ttl-seconds"} {
		v, ok := attrs[k]
		if !ok {
			t.Fatalf("%s absent — an omitted key leaves the stored value standing, it does not clear it", k)
		}
		if v != nil {
			t.Errorf("%s = %v, want JSON null", k, v)
		}
	}
}

func TestUpdateOIDCGrantOmitsAnUntouchedLifetime(t *testing.T) {
	// The other half of the same property: a nil outer pointer must send nothing, or
	// every PATCH that did not mention a lifetime would clear it.
	c, body, _ := newGrantFixture(t)
	enabled := false
	if _, err := c.UpdateOIDCGrant(context.Background(), "ogr-aaa",
		UpdateOIDCGrantRequest{Enabled: &enabled}); err != nil {
		t.Fatalf("update: %v", err)
	}
	attrs := sentAttrs(t, *body)
	for _, k := range []string{"token-ttl-seconds", "token-max-ttl-seconds"} {
		if _, ok := attrs[k]; ok {
			t.Errorf("%s was sent although it was not touched — that would clear it", k)
		}
	}
}

func TestOIDCGrantParsesNullableLifetimes(t *testing.T) {
	// The value/null contrast the fixture's list carries. A reader built on GetIntAttr
	// would report BOTH grants as 0, which is a lifetime the write boundary refuses --
	// so the second grant would read as holding a value it cannot hold.
	c, _, _ := newGrantFixture(t)
	list, err := c.ListOIDCGrants(context.Background())
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if len(list) != 2 {
		t.Fatalf("want 2, got %d", len(list))
	}
	if list[0].TokenTTLSeconds == nil || *list[0].TokenTTLSeconds != 1800 {
		t.Errorf("token-ttl-seconds not parsed: %v", list[0].TokenTTLSeconds)
	}
	if list[0].TokenMaxTTLSeconds == nil || *list[0].TokenMaxTTLSeconds != 7200 {
		t.Errorf("token-max-ttl-seconds not parsed: %v", list[0].TokenMaxTTLSeconds)
	}
	if list[1].TokenTTLSeconds != nil {
		t.Errorf("an explicit null must parse as nil (inherit), got %v", *list[1].TokenTTLSeconds)
	}
	if list[1].TokenMaxTTLSeconds != nil {
		t.Errorf("an explicit null must parse as nil (inherit), got %v", *list[1].TokenMaxTTLSeconds)
	}
}

func TestGetIntPtrAttrDistinguishesNullFromZero(t *testing.T) {
	// The helper itself, because every nullable integer read now rests on it. Driven
	// directly so the absent / null / zero / value cases are each pinned: zero is the
	// one GetIntAttr cannot tell from the other two.
	res := &Resource{Attributes: map[string]json.RawMessage{
		"nulled": json.RawMessage("null"),
		"zero":   json.RawMessage("0"),
		"set":    json.RawMessage("3600"),
		"empty":  json.RawMessage(""),
	}}
	if got := GetIntPtrAttr(res, "absent"); got != nil {
		t.Errorf("absent: want nil, got %v", *got)
	}
	if got := GetIntPtrAttr(res, "nulled"); got != nil {
		t.Errorf("null: want nil, got %v", *got)
	}
	if got := GetIntPtrAttr(res, "empty"); got != nil {
		t.Errorf("empty raw: want nil, got %v", *got)
	}
	// A real 0 is a VALUE and must survive as one. Collapsing it to nil would make the
	// helper no better than the non-zero guard it replaces.
	got := GetIntPtrAttr(res, "zero")
	if got == nil || *got != 0 {
		t.Errorf("zero: want a pointer to 0, got %v", got)
	}
	if got := GetIntPtrAttr(res, "set"); got == nil || *got != 3600 {
		t.Errorf("set: want 3600, got %v", got)
	}
}
