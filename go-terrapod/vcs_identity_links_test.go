package terrapod

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

const vcsLinkJSON = `{"id":"vcsid-aaa","type":"vcs-identity-links","attributes":{
  "provider":"github","host":"github.com","vcs-user-id":"583231","vcs-login":"Alice",
  "pinned-roles":["developers"],"linked-via":"declared","linked-at":"2026-11-30T12:00:00Z"}}`

func newVCSLinkFixture(t *testing.T, seen *[]map[string]any) *Client {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		if len(raw) > 0 {
			var body map[string]any
			if err := json.Unmarshal(raw, &body); err != nil {
				t.Errorf("request body is not JSON: %v", err)
			}
			*seen = append(*seen, body)
		}
		w.Header().Set("Content-Type", "application/vnd.api+json")
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/vcs-identity-links/hosts":
			_, _ = w.Write([]byte(`{"data":[{"id":"github:github.com","type":"vcs-identity-hosts",
			  "attributes":{"provider":"github","host":"github.com"}}],"meta":{"pagination":{}}}`))
		case r.Method == http.MethodPost && r.URL.Path == "/api/v1/vcs-identity-links/preview":
			_, _ = w.Write([]byte(`{"data":{"id":"583231","type":"vcs-accounts","attributes":{
			  "provider":"github","host":"github.com","vcs-user-id":"583231","vcs-login":"Alice",
			  "name":"Alice Example","avatar-url":"https://avatars.example/a"}}}`))
		case r.Method == http.MethodPost && r.URL.Path == "/api/v1/vcs-identity-links":
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(`{"data":` + vcsLinkJSON + `}`))
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/vcs-identity-links":
			_, _ = w.Write([]byte(`{"data":[` + vcsLinkJSON + `],
			  "meta":{"pagination":{"current-page":1,"page-size":100,"total-pages":1,"total-count":1}}}`))
		case r.Method == http.MethodDelete && r.URL.Path == "/api/v1/vcs-identity-links/vcsid-aaa":
			w.WriteHeader(http.StatusNoContent)
		case r.Method == http.MethodDelete:
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"errors":[{"status":"404","detail":"VCS identity link not found"}]}`))
		default:
			http.Error(w, "unhandled", http.StatusTeapot)
		}
	}))
	t.Cleanup(srv.Close)
	c, err := NewClient(Options{BaseURL: srv.URL, Token: "t"})
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func wantLink() VCSIdentityLink {
	return VCSIdentityLink{
		ID: "vcsid-aaa", Provider: "github", Host: "github.com", VCSUserID: "583231",
		VCSLogin: "Alice", PinnedRoles: []string{"developers"}, LinkedVia: "declared",
		LinkedAt: "2026-11-30T12:00:00Z",
	}
}

func TestListVCSIdentityHosts(t *testing.T) {
	var seen []map[string]any
	hosts, err := newVCSLinkFixture(t, &seen).ListVCSIdentityHosts(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if want := []VCSIdentityHost{{Provider: "github", Host: "github.com"}}; !reflect.DeepEqual(hosts, want) {
		t.Errorf("hosts = %+v, want %+v", hosts, want)
	}
}

func TestPreviewVCSIdentityLink(t *testing.T) {
	var seen []map[string]any
	acct, err := newVCSLinkFixture(t, &seen).PreviewVCSIdentityLink(t.Context(), "github", "github.com", "alice")
	if err != nil {
		t.Fatal(err)
	}
	want := &VCSAccount{
		Provider: "github", Host: "github.com", VCSUserID: "583231", VCSLogin: "Alice",
		Name: "Alice Example", AvatarURL: "https://avatars.example/a",
	}
	if !reflect.DeepEqual(acct, want) {
		t.Errorf("account = %+v, want %+v", acct, want)
	}
	attrs := seen[0]["data"].(map[string]any)["attributes"].(map[string]any)
	if attrs["vcs-login"] != "alice" || attrs["host"] != "github.com" || attrs["provider"] != "github" {
		t.Errorf("preview sent %v", attrs)
	}
}

func TestCreateVCSIdentityLinkSendsEveryField(t *testing.T) {
	var seen []map[string]any
	req := CreateVCSIdentityLinkRequest{
		Provider: "github", Host: "github.com", VCSLogin: "alice", PinnedRoles: []string{"developers"},
	}
	link, err := newVCSLinkFixture(t, &seen).CreateVCSIdentityLink(t.Context(), req)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(*link, wantLink()) {
		t.Errorf("link = %+v, want %+v", *link, wantLink())
	}
	data := seen[0]["data"].(map[string]any)
	if data["type"] != "vcs-identity-links" {
		t.Errorf("type = %v", data["type"])
	}
	attrs := data["attributes"].(map[string]any)
	// Every tagged request field must reach the wire under its own name.
	for name := range wireNames(req) {
		if _, ok := attrs[name]; !ok {
			t.Errorf("request field %q was not sent; attributes = %v", name, attrs)
		}
	}
}

func TestListVCSIdentityLinks(t *testing.T) {
	var seen []map[string]any
	c := newVCSLinkFixture(t, &seen)
	for name, list := range map[string]func() ([]VCSIdentityLink, error){
		"one page": func() ([]VCSIdentityLink, error) { return c.ListVCSIdentityLinks(t.Context()) },
		"all":      func() ([]VCSIdentityLink, error) { return c.ListAllVCSIdentityLinks(t.Context()) },
	} {
		links, err := list()
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !reflect.DeepEqual(links, []VCSIdentityLink{wantLink()}) {
			t.Errorf("%s: links = %+v", name, links)
		}
	}
}

func TestDeleteVCSIdentityLink(t *testing.T) {
	var seen []map[string]any
	c := newVCSLinkFixture(t, &seen)
	if err := c.DeleteVCSIdentityLink(t.Context(), "vcsid-aaa"); err != nil {
		t.Fatal(err)
	}
	if err := c.DeleteVCSIdentityLink(t.Context(), "vcsid-someone-elses"); !IsNotFound(err) {
		t.Errorf("deleting a link that is not yours: err = %v, want a NotFoundError", err)
	}
}

func TestListVCSIdentityHostsPagesToTheEnd(t *testing.T) {
	pages := map[string]string{
		"1": `{"data":[{"id":"github:github.com","type":"vcs-identity-hosts","attributes":{"provider":"github","host":"github.com"}}],
		  "meta":{"pagination":{"current-page":1,"page-size":1,"total-pages":2,"total-count":2}}}`,
		"2": `{"data":[{"id":"gitlab:gitlab.com","type":"vcs-identity-hosts","attributes":{"provider":"gitlab","host":"gitlab.com"}}],
		  "meta":{"pagination":{"current-page":2,"page-size":1,"total-pages":2,"total-count":2}}}`,
	}
	var requested []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/vcs-identity-links/hosts" {
			t.Errorf("unexpected path %q", r.URL.Path)
		}
		page := r.URL.Query().Get("page[number]")
		requested = append(requested, page)
		body, ok := pages[page]
		if !ok {
			t.Fatalf("unexpected page request: %q", page)
		}
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(srv.Close)
	c, err := NewClient(Options{BaseURL: srv.URL, Token: "t"})
	if err != nil {
		t.Fatal(err)
	}
	hosts, err := c.ListVCSIdentityHosts(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	want := []VCSIdentityHost{{Provider: "github", Host: "github.com"}, {Provider: "gitlab", Host: "gitlab.com"}}
	if !reflect.DeepEqual(hosts, want) {
		t.Errorf("hosts = %+v, want %+v", hosts, want)
	}
	if !reflect.DeepEqual(requested, []string{"1", "2"}) {
		t.Errorf("requested pages %v, want [1 2]", requested)
	}
}
