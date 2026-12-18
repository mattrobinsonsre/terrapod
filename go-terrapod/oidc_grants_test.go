package terrapod

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

func newTrustFixture(t *testing.T) (*Client, *[]byte, *[]string) {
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
		const one = `{"data":{"id":"otp-aaa","type":"oidc-trust-policies","attributes":{
		  "name":"gh-publish","issuer":"gh","conditions":{"repository_id":"123"},
		  "pinned-roles":["publisher"],"enabled":true,"issuer-declared":true,
		  "created-by":"a@example.com"}}}`
		switch {
		case r.URL.Path == "/api/v1/oidc-trust-policies/issuers":
			_, _ = w.Write([]byte(`{"data":[
			  {"id":"gh","type":"declared-issuers","attributes":{"name":"gh","issuer-url":"https://token.actions.githubusercontent.com","audience":"https://tp.example","is-self":false}},
			  {"id":"self","type":"declared-issuers","attributes":{"name":"self","issuer-url":"https://tp.example","audience":"","is-self":true}}]}`))
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/oidc-trust-policies":
			_, _ = w.Write([]byte(`{"data":[{"id":"otp-aaa","type":"oidc-trust-policies","attributes":{
			  "name":"gh-publish","issuer":"gh","conditions":{"repository_id":"123"},
			  "pinned-roles":["publisher"],"enabled":true,"issuer-declared":true}},
			  {"id":"otp-bbb","type":"oidc-trust-policies","attributes":{
			  "name":"stale","issuer":"gone","conditions":{"sub":"x"},
			  "pinned-roles":["planner"],"enabled":true,"issuer-declared":false}}]}`))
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

func TestCreateOIDCTrustPolicySendsEveryGrantField(t *testing.T) {
	c, body, _ := newTrustFixture(t)
	got, err := c.CreateOIDCTrustPolicy(context.Background(), CreateOIDCTrustPolicyRequest{
		Name:        "gh-publish",
		Issuer:      "gh",
		Conditions:  map[string]string{"repository_id": "123"},
		PinnedRoles: []string{"publisher"},
		Enabled:     true,
	})
	if err != nil {
		t.Fatalf("create: %v", err)
	}
	if got.ID != "otp-aaa" || got.Issuer != "gh" {
		t.Fatalf("parsed wrong: %+v", got)
	}

	// Both halves of the grant must be on the wire. A request missing its conditions
	// would be refused; one missing its pinned roles would be a token with no ceiling.
	var sent struct {
		Data struct {
			Attributes map[string]any `json:"attributes"`
		} `json:"data"`
	}
	if err := json.Unmarshal(*body, &sent); err != nil {
		t.Fatalf("unmarshal sent body: %v", err)
	}
	for _, k := range []string{"name", "issuer", "conditions", "pinned-roles", "enabled"} {
		if _, ok := sent.Data.Attributes[k]; !ok {
			t.Errorf("attribute %q missing from the request body", k)
		}
	}
}

func TestOIDCTrustPolicyParsesIssuerDeclared(t *testing.T) {
	// The flag an operator needs to see which policies are inert, without diffing the
	// row against their values file.
	c, _, _ := newTrustFixture(t)
	list, err := c.ListOIDCTrustPolicies(context.Background())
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
	if len(list[0].PinnedRoles) != 1 || list[0].PinnedRoles[0] != "publisher" {
		t.Errorf("pinned-roles not parsed: %v", list[0].PinnedRoles)
	}
}

func TestUpdateOIDCTrustPolicySendsOnlyWhatWasSet(t *testing.T) {
	// An untouched issuer must not be sent, or the server would hold it to the live
	// config and a policy naming a departed issuer would become uneditable (#316).
	c, body, _ := newTrustFixture(t)
	enabled := false
	if _, err := c.UpdateOIDCTrustPolicy(context.Background(), "otp-aaa",
		UpdateOIDCTrustPolicyRequest{Enabled: &enabled}); err != nil {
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
		t.Error("issuer was sent although it was not set — that makes a departed-issuer policy uneditable")
	}
	if v, ok := sent.Data.Attributes["enabled"]; !ok || v != false {
		t.Errorf("enabled=false not sent: %v", sent.Data.Attributes)
	}
}

func TestListDeclaredOIDCIssuersReportsSelf(t *testing.T) {
	c, _, _ := newTrustFixture(t)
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
}

func TestDeleteOIDCTrustPolicyHitsTheRightPath(t *testing.T) {
	c, _, paths := newTrustFixture(t)
	if err := c.DeleteOIDCTrustPolicy(context.Background(), "otp-aaa"); err != nil {
		t.Fatalf("delete: %v", err)
	}
	if len(*paths) != 1 || (*paths)[0] != "DELETE /api/v1/oidc-trust-policies/otp-aaa" {
		t.Fatalf("wrong path: %v", *paths)
	}
}
