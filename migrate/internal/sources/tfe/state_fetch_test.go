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
