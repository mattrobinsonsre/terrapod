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
		  "created-by":"a@example.com"}}}`
		switch {
		case r.URL.Path == "/api/v1/oidc-grants/issuers":
			_, _ = w.Write([]byte(`{"data":[
			  {"id":"gh","type":"declared-issuers","attributes":{"name":"gh","issuer-url":"https://token.actions.githubusercontent.com","audience":"https://tp.example","is-self":false}},
			  {"id":"self","type":"declared-issuers","attributes":{"name":"self","issuer-url":"https://tp.example","audience":"","is-self":true}}]}`))
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/oidc-grants":
			_, _ = w.Write([]byte(`{"data":[{"id":"ogr-aaa","type":"oidc-grants","attributes":{
			  "name":"gh-publish","issuer":"gh","conditions":{"repository_id":"123"},
			  "roles":["publisher"],"enabled":true,"issuer-declared":true}},
			  {"id":"ogr-bbb","type":"oidc-grants","attributes":{
			  "name":"stale","issuer":"gone","conditions":{"sub":"x"},
			  "roles":["planner"],"enabled":true,"issuer-declared":false}}]}`))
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
