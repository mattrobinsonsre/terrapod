package tfe

import (
	"context"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
)

func TestFetchSignedURLAuth(t *testing.T) {
	var gotAuth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		if gotAuth != "Bearer tok" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(`{"version":4}`))
	}))
	defer srv.Close()

	if _, err := fetchSignedURL(context.Background(), srv.URL+"/api/state", srv.URL, "tok"); err != nil {
		t.Fatalf("same-origin download: %v", err)
	}
	if gotAuth != "Bearer tok" {
		t.Fatalf("same-origin: Authorization = %q", gotAuth)
	}

	if _, err := fetchSignedURL(context.Background(), srv.URL+"/signed", "https://app.terraform.io", "tok"); err == nil {
		t.Fatal("other-origin download: expected 401 without a token")
	}
	if gotAuth != "" {
		t.Fatalf("other-origin: token leaked as %q", gotAuth)
	}
}

func TestSameOrigin(t *testing.T) {
	cases := []struct {
		url, address string
		want         bool
	}{
		{"https://app.terraform.io/api/v2/state", "https://app.terraform.io", true},
		{"https://APP.terraform.io/x", "https://app.terraform.io/", true},
		{"https://app.terraform.io:443/x", "https://app.terraform.io", true},
		{"https://app.terraform.io.evil.example/x", "https://app.terraform.io", false},
		// SUFFIX confusion -- the attacker host ENDS with the real one. The two rows
		// above are PREFIX confusion, and a comparison relaxed to HasSuffix/Contains
		// passes every one of them while sending the token to an attacker. Measured:
		// with EqualFold swapped for HasSuffix the whole package still passed.
		{"https://evil.app.terraform.io/x", "https://app.terraform.io", false},
		{"https://attackerapp.terraform.io/x", "https://app.terraform.io", false},
		{"https://app.terraform.ioevil.example/x", "https://app.terraform.io", false},
		{"https://app.terraform.io@evil.example/x", "https://app.terraform.io", false},
		{"https://user@app.terraform.io/x", "https://app.terraform.io", false},
		{"http://app.terraform.io/x", "https://app.terraform.io", false},
		{"https://app.terraform.io:8443/x", "https://app.terraform.io", false},
		{"https://archivist.terraform.io/x", "https://app.terraform.io", false},
		{"https://app.terraform.io/x", "", false},
	}
	for _, c := range cases {
		u, err := url.Parse(c.url)
		if err != nil {
			t.Fatal(err)
		}
		if got := sameOrigin(u, c.address); got != c.want {
			t.Errorf("sameOrigin(%q, %q) = %v, want %v", c.url, c.address, got, c.want)
		}
	}
}

// The origin check must run on EVERY hop, not just the first. Go's own
// shouldCopyHeaderOnRedirect re-attaches Authorization whenever the next hop is
// the same host or a subdomain of the previous one, comparing url.Hostname()
// alone -- so without a CheckRedirect the token's destination is chosen by the
// server's Location header rather than by sameOrigin.
//
// Both servers here are 127.0.0.1 on different ports, which is precisely a case
// Go treats as same-host (it ignores the port) and sameOrigin treats as a
// different origin (it compares host:port). So this test fails on a build
// without the CheckRedirect and passes with it.
func TestRedirectDoesNotCarryTheTokenOffOrigin(t *testing.T) {
	var got string
	var hits int
	dest := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		got = r.Header.Get("Authorization")
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer dest.Close()

	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, dest.URL+"/blob", http.StatusFound)
	}))
	defer origin.Close()

	body, err := fetchSignedURL(context.Background(), origin.URL+"/state", origin.URL, "SECRET-TFE-TOKEN")
	if err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if string(body) != `{"ok":true}` {
		t.Fatalf("body = %q", body)
	}
	if hits != 1 {
		t.Fatalf("redirect was not followed: dest hits = %d", hits)
	}
	if got != "" {
		t.Errorf("the token crossed the redirect to a different origin: Authorization = %q", got)
	}
}

// And the same-origin hop must KEEP it -- a redirect within the TFE host itself
// is the ordinary case and must still authenticate.
func TestRedirectWithinTheSameOriginKeepsTheToken(t *testing.T) {
	var got string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/state" {
			http.Redirect(w, r, "/state/blob", http.StatusFound)
			return
		}
		got = r.Header.Get("Authorization")
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()

	if _, err := fetchSignedURL(context.Background(), srv.URL+"/state", srv.URL, "SECRET-TFE-TOKEN"); err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if got != "Bearer SECRET-TFE-TOKEN" {
		t.Errorf("same-origin redirect lost the token: Authorization = %q", got)
	}
}
