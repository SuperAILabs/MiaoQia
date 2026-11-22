package research

import (
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"strconv"

	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/research/api"
)

func mountRoutes(env *runtime.Env, public *http.ServeMux) {
	lookup := func() (api.CaseService, bool) {
		if env == nil || env.Bindings == nil {
			return nil, false
		}
		svc, ok := runtime.Lookup[api.CaseService](env.Bindings, api.CaseServiceBinding)
		return svc, ok && svc != nil
	}

	public.HandleFunc("POST /v1/research/cases", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "research_cases_unavailable")
			return
		}
		mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		var req api.CreateA02CaseRequest
		if err != nil || mediaType != "application/json" ||
			decodeStrictJSON(http.MaxBytesReader(w, r.Body, 16384), &req) != nil {
			writeProblem(w, http.StatusBadRequest, "invalid_research_case_request")
			return
		}
		res, err := svc.CreateOrReuseA02Case(r.Context(), req)
		if err != nil {
			writeCaseError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, res)
	})

	public.HandleFunc("GET /v1/research/cases", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "research_cases_unavailable")
			return
		}
		limit := defaultCaseListLimit
		if raw := r.URL.Query().Get("limit"); raw != "" {
			n, err := strconv.Atoi(raw)
			if err != nil || n < 1 || n > maxCaseListLimit {
				writeProblem(w, http.StatusBadRequest, "invalid_research_case_request")
				return
			}
			limit = n
		}
		items, err := svc.ListCases(r.Context(), limit)
		if err != nil {
			writeCaseError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"items": items})
	})

	public.HandleFunc("GET /v1/research/cases/{caseID}", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "research_cases_unavailable")
			return
		}
		res, err := svc.GetCase(r.Context(), r.PathValue("caseID"))
		if err != nil {
			writeCaseError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, res)
	})
}

func writeCaseError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, api.ErrInvalidA02Request):
		writeProblem(w, http.StatusBadRequest, "invalid_research_case_request")
	case errors.Is(err, api.ErrA02AccessDenied):
		writeProblem(w, http.StatusForbidden, "research_case_denied")
	case errors.Is(err, api.ErrCaseNotFound):
		writeProblem(w, http.StatusNotFound, "research_case_not_found")
	default:
		writeProblem(w, http.StatusServiceUnavailable, "research_cases_unavailable")
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeProblem(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/problem+json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"type":   "urn:miaoqia:error:" + code,
		"title":  code,
		"status": status,
	})
}

func decodeStrictJSON(r io.Reader, dst any) error {
	dec := json.NewDecoder(r)
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return errors.New("unexpected trailing JSON")
	}
	return nil
}
