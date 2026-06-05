package main

import (
	"encoding/json"
	"log"
	"net/http"
	"os"
	"strings"

	emailverifier "github.com/AfterShip/email-verifier"
)

type response struct {
	Email        string                       `json:"email"`
	Reachable    string                       `json:"reachable"`
	Syntax       *emailverifier.Syntax        `json:"syntax"`
	SMTP         *emailverifier.SMTP          `json:"smtp"`
	Gravatar     *emailverifier.Gravatar      `json:"gravatar"`
	Suggestion   string                       `json:"suggestion"`
	Disposable   bool                         `json:"disposable"`
	RoleAccount  bool                         `json:"role_account"`
	Free         bool                         `json:"free"`
	HasMxRecords bool                         `json:"has_mx_records"`
}

func newVerifier() *emailverifier.Verifier {
	v := emailverifier.NewVerifier().
		EnableDomainSuggest().
		EnableGravatarCheck()
	if os.Getenv("AFTERSHIP_ENABLE_SMTP") == "true" {
		v = v.EnableSMTPCheck()
		if os.Getenv("AFTERSHIP_ENABLE_CATCHALL") == "true" {
			v = v.EnableCatchAllCheck()
		}
		if hello := os.Getenv("AFTERSHIP_HELLO_NAME"); hello != "" {
			v = v.HelloName(hello)
		}
		if from := os.Getenv("AFTERSHIP_FROM_EMAIL"); from != "" {
			v = v.FromEmail(from)
		}
	}
	return v
}

var verifier = newVerifier()
var smtpEnabled = os.Getenv("AFTERSHIP_ENABLE_SMTP") == "true"

func health(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write([]byte(`{"status":"ok"}`))
}

func verify(w http.ResponseWriter, r *http.Request) {
	path := strings.TrimPrefix(r.URL.Path, "/v1/")
	parts := strings.SplitN(path, "/", 2)
	if len(parts) < 1 || parts[0] == "" {
		http.Error(w, "missing email", http.StatusBadRequest)
		return
	}
	email := parts[0]

	syntax := verifier.ParseAddress(email)
	out := response{
		Email:     email,
		Syntax:    &syntax,
		Reachable: "unknown",
	}
	if !syntax.Valid {
		writeJSON(w, out)
		return
	}

	out.Disposable = verifier.IsDisposable(syntax.Domain)
	out.RoleAccount = verifier.IsRoleAccount(syntax.Username)
	out.Free = verifier.IsFreeDomain(syntax.Domain)

	if sug := verifier.SuggestDomain(syntax.Domain); sug != "" {
		out.Suggestion = sug
	}

	if grav, err := verifier.CheckGravatar(email); err == nil && grav != nil {
		out.Gravatar = grav
	}

	if mx, err := verifier.CheckMX(syntax.Domain); err == nil && mx != nil {
		out.HasMxRecords = mx.HasMXRecord
	}

	if smtpEnabled && out.HasMxRecords {
		if smtp, err := verifier.CheckSMTP(syntax.Domain, syntax.Username); err == nil && smtp != nil {
			out.SMTP = smtp
			if smtp.Deliverable {
				out.Reachable = "yes"
			} else if smtp.Disabled || !smtp.HostExists {
				out.Reachable = "no"
			}
		}
	}

	writeJSON(w, out)
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

func main() {
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/health", health)
	mux.HandleFunc("/v1/", verify)
	addr := ":" + envOr("PORT", "8080")
	log.Printf("aftership-verifier listening on %s (smtp=%v)", addr, smtpEnabled)
	log.Fatal(http.ListenAndServe(addr, mux))
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}
