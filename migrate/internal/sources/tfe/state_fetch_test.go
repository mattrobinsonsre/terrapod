package tfe

import (
	"context"
	"net/http"
	"net/http/httptest"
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
