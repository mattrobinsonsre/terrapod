package terrapod

import (
	"context"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

func exchangeServer(t *testing.T, h http.HandlerFunc) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	return srv
}

func okBody(token string) string {
	return `{"data":{"type":"authentication-tokens","id":"at-x","attributes":{
	  "token":"` + token + `","expires-at":"2026-12-18T14:00:00Z",
	  "roles":["publisher","planner"],"grant":"release-publisher"}}}`
}

// The whole point of this call: the OIDC token is the credential, so the request
// must carry NO Authorization header. A client built the ordinary way would send
// one, which is why this goes through its own constructor.
func TestTheExchangeSendsNoAuthorizationHeader(t *testing.T) {
	var gotAuth, gotPath, gotBody string
	srv := exchangeServer(t, func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		gotPath = r.URL.Path
		b, _ := io.ReadAll(r.Body)
		gotBody = string(b)
		_, _ = w.Write([]byte(okBody("tp-raw-token")))
	})

	out, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "the.oidc.token", Grant: "release-publisher",
	})
	if err != nil {
		t.Fatalf("exchange: %v", err)
	}
	if gotAuth != "" {
		t.Errorf("Authorization must be absent, got %q", gotAuth)
	}
	if gotPath != "/api/v1/auth/oidc-exchange" {
		t.Errorf("path = %q", gotPath)
	}
	// Both the token and the grant reach the server. Asserted together because a
	// request carrying one without the other is accepted-looking and refused.
	for _, want := range []string{`"token":"the.oidc.token"`, `"grant":"release-publisher"`} {
		if !strings.Contains(gotBody, want) {
			t.Errorf("body is missing %s: %s", want, gotBody)
		}
	}
	if out.Token != "tp-raw-token" || out.Grant != "release-publisher" {
		t.Errorf("out = %+v", out)
	}
	if len(out.Roles) != 2 {
		t.Errorf("roles = %v", out.Roles)
	}
	if !out.ExpiresAt.Equal(time.Date(2026, 12, 18, 14, 0, 0, 0, time.UTC)) {
		t.Errorf("expires = %v", out.ExpiresAt)
	}
}

// Absent means "take the grant's default", so the key must not be sent at all --
// sending 0 would be refused by the write boundary as a lifetime.
func TestAnAbsentDurationSendsNoKey(t *testing.T) {
	var body string
	srv := exchangeServer(t, func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		body = string(b)
		_, _ = w.Write([]byte(okBody("t")))
	})
	if _, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "x", Grant: "g",
	}); err != nil {
		t.Fatalf("exchange: %v", err)
	}
	if strings.Contains(body, "duration-seconds") {
		t.Errorf("an absent duration must send no key at all: %s", body)
	}
}

func TestADurationIsSentAsAnInteger(t *testing.T) {
	var body map[string]any
	srv := exchangeServer(t, func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&body)
		_, _ = w.Write([]byte(okBody("t")))
	})
	if _, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "x", Grant: "g", DurationSeconds: 900,
	}); err != nil {
		t.Fatalf("exchange: %v", err)
	}
	attrs, _ := body["data"].(map[string]any)["attributes"].(map[string]any)
	// JSON has one number type, so 900 arrives as a float64 -- what matters is
	// that it is not a STRING, which the route refuses with a 422.
	if v, ok := attrs["duration-seconds"].(float64); !ok || v != 900 {
		t.Errorf("duration-seconds = %#v", attrs["duration-seconds"])
	}
}

// Caught before the request, so a caller gets a message naming the field rather
// than the server's one indistinguishable refusal -- which says nothing and would
// send them looking at their trust configuration.
func TestTheRequiredInputsAreCheckedLocally(t *testing.T) {
	for _, tc := range []struct {
		name string
		opts ExchangeOptions
		want string
	}{
		{"no token", ExchangeOptions{BaseURL: "https://x.example", Grant: "g"}, "credential"},
		{"no grant", ExchangeOptions{BaseURL: "https://x.example", Token: "t"}, "Grant is required"},
		{"negative duration", ExchangeOptions{
			BaseURL: "https://x.example", Token: "t", Grant: "g", DurationSeconds: -1,
		}, "must not be negative"},
		{"no base url", ExchangeOptions{Token: "t", Grant: "g"}, "BaseURL"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := ExchangeOIDCToken(context.Background(), tc.opts)
			if err == nil {
				t.Fatal("expected a refusal")
			}
			if !strings.Contains(err.Error(), tc.want) {
				t.Errorf("error %q does not mention %q", err, tc.want)
			}
		})
	}
}

// The transport protections are inherited rather than reimplemented. Asserted
// because the exchange builds its client through a different door, and the whole
// reason that door shares a constructor is so these still apply.
func TestItRefusesPlaintextToANonLoopbackHost(t *testing.T) {
	_, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: "http://terrapod.internal", Token: "t", Grant: "g",
	})
	if err == nil || !strings.Contains(err.Error(), "http://") {
		t.Fatalf("plaintext to a remote host must be refused, got %v", err)
	}
	// ...and loopback is still allowed, or every httptest-backed caller breaks.
	srv := exchangeServer(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(okBody("t")))
	})
	if _, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "t", Grant: "g",
	}); err != nil {
		t.Fatalf("loopback must still work: %v", err)
	}
}

// A 2xx with no token is not something a caller can act on. Returning it would
// surface as an empty Authorization header several calls later, far from here.
func TestASuccessCarryingNoTokenIsAnError(t *testing.T) {
	srv := exchangeServer(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"data":{"type":"authentication-tokens","id":"at-x","attributes":{}}}`))
	})
	_, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "t", Grant: "g",
	})
	if err == nil || !strings.Contains(err.Error(), "no token") {
		t.Fatalf("expected a no-token error, got %v", err)
	}
}

// A transient 5xx on the way to getting a credential must not fail the pipeline
// step -- the SDK's bounded retry is inherited, and the handler is safe to retry
// because a refused exchange mints nothing.
func TestATransientServerErrorIsRetried(t *testing.T) {
	var calls int
	srv := exchangeServer(t, func(w http.ResponseWriter, _ *http.Request) {
		calls++
		if calls < 2 {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		_, _ = w.Write([]byte(okBody("after-retry")))
	})
	out, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "t", Grant: "g",
	})
	if err != nil {
		t.Fatalf("a 502 must be retried: %v", err)
	}
	if out.Token != "after-retry" || calls < 2 {
		t.Errorf("token = %q after %d call(s)", out.Token, calls)
	}
}

// A 401 is the server's one indistinguishable refusal. It must NOT be retried --
// it is final, and retrying would turn one rejected token into several.
func TestARefusalIsNotRetried(t *testing.T) {
	var calls int
	srv := exchangeServer(t, func(w http.ResponseWriter, _ *http.Request) {
		calls++
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"errors":[{"detail":"The presented token was not accepted","status":"401"}]}`))
	})
	if _, err := ExchangeOIDCToken(context.Background(), ExchangeOptions{
		BaseURL: srv.URL, Token: "t", Grant: "g",
	}); err == nil {
		t.Fatal("expected a refusal")
	}
	if calls != 1 {
		t.Errorf("a 401 is final and must be attempted once, got %d", calls)
	}
}

// The retry opt-out of method safety is worth exactly as much as the number of
// things that set it. Derived from the source rather than from a list, so a
// second opt-in anywhere in the package fails here rather than being noticed by
// whoever debugs the double-write it causes.
func TestOnlyTheExchangeOptsOutOfMethodSafety(t *testing.T) {
	// Each file parsed individually rather than through parser.ParseDir, which is
	// deprecated: it cannot see build tags, so it can silently associate a file
	// with the wrong package -- and a gate that reads the wrong set of files is
	// exactly the failure this one exists to prevent.
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatalf("read the package directory: %v", err)
	}
	fset := token.NewFileSet()
	var setters []string
	var parsed int
	for _, e := range entries {
		name := e.Name()
		if e.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, perr := parser.ParseFile(fset, name, nil, 0)
		if perr != nil {
			t.Fatalf("parse %s: %v", name, perr)
		}
		parsed++
		ast.Inspect(file, func(n ast.Node) bool {
			as, ok := n.(*ast.AssignStmt)
			if !ok {
				return true
			}
			for _, lhs := range as.Lhs {
				sel, ok := lhs.(*ast.SelectorExpr)
				if ok && sel.Sel.Name == "retryUnsafeMethods" {
					setters = append(setters, name)
				}
			}
			return true
		})
	}
	// A floor, because a walk that stops matching reports zero setters and reads
	// as "exactly one is intended" having inspected nothing at all.
	if parsed < 20 {
		t.Fatalf("only %d source file(s) were parsed; the walk is not reading the package", parsed)
	}
	if len(setters) != 1 {
		t.Fatalf("retryUnsafeMethods is assigned in %d place(s): %v — exactly one is "+
			"intended, and every other POST in this SDK is deliberately not retried", len(setters), setters)
	}
	if !strings.HasSuffix(setters[0], "oidc_exchange.go") {
		t.Errorf("the one opt-in has moved to %s", setters[0])
	}
}
