package assessment

import (
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"strconv"

	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/api"
)

func mountRoutes(env *runtime.Env, public *http.ServeMux) {
	lookup := func() (api.Service, bool) {
		if env == nil || env.Bindings == nil {
			return nil, false
		}
		svc, ok := runtime.Lookup[api.Service](env.Bindings, api.ServiceBinding)
		return svc, ok && svc != nil
	}

	public.HandleFunc("POST /v1/assessments", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "assessment_unavailable")
			return
		}
		mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		var req api.CreateAssessmentRequest
		if err != nil || mediaType != "application/json" ||
			decodeStrictJSON(http.MaxBytesReader(w, r.Body, 32768), &req) != nil {
			writeProblem(w, http.StatusBadRequest, "invalid_assessment_request")
			return
		}
		res, err := svc.CreateAssessment(r.Context(), req)
		if err != nil {
			writeAssessmentError(w, err)
			return
		}
		writeJSON(w, http.StatusCreated, res)
	})

	public.HandleFunc("GET /v1/assessments", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "assessment_unavailable")
			return
		}
		limit := defaultListLimit
		if raw := r.URL.Query().Get("limit"); raw != "" {
			n, err := strconv.Atoi(raw)
			if err != nil || n < 1 || n > maxListLimit {
				writeProblem(w, http.StatusBadRequest, "invalid_assessment_request")
				return
			}
			limit = n
		}
		items, err := svc.ListAssessments(r.Context(), limit)
		if err != nil {
			writeAssessmentError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"items": items})
	})

	public.HandleFunc("GET /v1/assessments/{assessmentID}", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "assessment_unavailable")
			return
		}
		res, err := svc.GetAssessment(r.Context(), r.PathValue("assessmentID"))
		if err != nil {
			writeAssessmentError(w, err)
			return
		}
		writeJSON(w, http.StatusOK, res)
	})

	public.HandleFunc("POST /v1/assessments/{assessmentID}/decisions", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		svc, ok := lookup()
		if !ok {
			writeProblem(w, http.StatusServiceUnavailable, "assessment_unavailable")
			return
		}
		mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		var req api.RecordDecisionRequest
		if err != nil || mediaType != "application/json" ||
			decodeStrictJSON(http.MaxBytesReader(w, r.Body, 16384), &req) != nil {
			writeProblem(w, http.StatusBadRequest, "invalid_decision_request")
			return
		}
		pathID := r.PathValue("assessmentID")
		if req.AssessmentID != "" && req.AssessmentID != pathID {
			writeProblem(w, http.StatusBadRequest, "invalid_decision_request")
			return
		}
		req.AssessmentID = pathID
		res, err := svc.RecordDecision(r.Context(), req)
		if err != nil {
			writeAssessmentError(w, err)
			return
		}
		writeJSON(w, http.StatusCreated, res)
	})
}

func writeAssessmentError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, api.ErrInvalidRequest):
		writeProblem(w, http.StatusBadRequest, "invalid_assessment_request")
	case errors.Is(err, api.ErrAccessDenied):
		writeProblem(w, http.StatusForbidden, "assessment_denied")
	case errors.Is(err, api.ErrNotFound):
		writeProblem(w, http.StatusNotFound, "assessment_not_found")
	case errors.Is(err, api.ErrOverrideApprovalUnavailable):
		writeProblem(w, http.StatusServiceUnavailable, "override_approval_unavailable")
	default:
		writeProblem(w, http.StatusServiceUnavailable, "assessment_unavailable")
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
