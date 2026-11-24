package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
)

// Structured output modes of an OpenAI / OpenAI-compatible endpoint.
const (
	// StructuredJSONSchema sends json_schema with the output schema.
	StructuredJSONSchema = "json_schema"
	// StructuredJSONObject sends json_object and puts the schema in the system/instructions
	// message, for vendors without JSON Schema support. The gateway validates the output either way.
	StructuredJSONObject = "json_object"
)

// Wire protocols supported by OpenAICompatible.
const (
	// ProtocolResponses targets POST /responses (OpenAI Responses API, default for OpenAI & openai_compatible).
	ProtocolResponses = "responses"
	// ProtocolChatCompletions targets POST /chat/completions (legacy endpoint for vendors not yet on Responses API).
	ProtocolChatCompletions = "chat_completions"
)

// OpenAICompatibleConfig configures one vendor speaking OpenAI Responses API or legacy Chat Completions.
type OpenAICompatibleConfig struct {
	Vendor  string // name used in errors, for example openai or deepseek
	BaseURL string // base URL (without /responses or /chat/completions)
	APIKey  string
	// Protocol selects ProtocolResponses (default) or ProtocolChatCompletions.
	Protocol string
	// Structured is StructuredJSONSchema or StructuredJSONObject.
	Structured string
	// Strict enables json_schema.strict for schemas written for it (the fixed decision schemas); generate
	// schemas from callers are sent non-strict and validated by the gateway.
	Strict bool
	// ReasoningEffort sets reasoning.effort on ProtocolResponses when non-empty
	// (none, low, medium, high, xhigh, max).
	ReasoningEffort string
	// MaxTokensParam is the legacy Chat Completions field for the output cap: max_tokens or max_completion_tokens.
	MaxTokensParam string
	// DefaultMaxTokens is sent when the call sets no output cap (request-billed decision endpoints).
	DefaultMaxTokens int
}

// OpenAICompatible is the adapter for OpenAI Responses API and OpenAI-compatible endpoints
// (OpenAI, openai_compatible relays, DeepSeek, Doubao on Volcengine Ark, and Google Gemini).
type OpenAICompatible struct {
	cfg  OpenAICompatibleConfig
	http vendorHTTP
}

var _ Provider = (*OpenAICompatible)(nil)

// NewOpenAICompatible builds the adapter; client nil means http.DefaultClient. The endpoint timeout comes from the gateway's context.
func NewOpenAICompatible(cfg OpenAICompatibleConfig, client *http.Client) (*OpenAICompatible, error) {
	if cfg.BaseURL == "" || cfg.APIKey == "" {
		return nil, fmt.Errorf("%s: base URL and API key are required", cfg.Vendor)
	}
	if err := validateHTTPBaseURL(cfg.BaseURL); err != nil {
		return nil, fmt.Errorf("%s: invalid base URL: %w", cfg.Vendor, err)
	}
	switch cfg.Protocol {
	case "":
		cfg.Protocol = ProtocolResponses
	case ProtocolResponses, ProtocolChatCompletions:
	default:
		return nil, fmt.Errorf("%s: unknown protocol %q", cfg.Vendor, cfg.Protocol)
	}
	switch cfg.Structured {
	case StructuredJSONSchema, StructuredJSONObject:
	default:
		return nil, fmt.Errorf("%s: unknown structured output mode %q", cfg.Vendor, cfg.Structured)
	}
	switch cfg.ReasoningEffort {
	case "", "none", "low", "medium", "high", "xhigh", "max":
	default:
		return nil, fmt.Errorf("%s: unknown reasoning effort %q", cfg.Vendor, cfg.ReasoningEffort)
	}
	switch cfg.MaxTokensParam {
	case "":
		cfg.MaxTokensParam = "max_tokens"
	case "max_tokens", "max_completion_tokens":
	default:
		return nil, fmt.Errorf("%s: unknown max tokens parameter %q", cfg.Vendor, cfg.MaxTokensParam)
	}
	if cfg.DefaultMaxTokens <= 0 {
		cfg.DefaultMaxTokens = defaultDecisionMaxTokens
	}
	if client == nil {
		client = http.DefaultClient
	}
	cfg.BaseURL = strings.TrimRight(cfg.BaseURL, "/")
	return &OpenAICompatible{cfg: cfg, http: vendorHTTP{client: client, vendor: cfg.Vendor}}, nil
}

// defaultDecisionMaxTokens is the output cap for calls that set none; it bounds reasoning tokens as well.
const defaultDecisionMaxTokens = 1024

type oaiResponse struct {
	Choices []struct {
		Message struct {
			Content *string `json:"content"`
			Refusal *string `json:"refusal"`
		} `json:"message"`
		FinishReason string `json:"finish_reason"`
	} `json:"choices"`
	Usage *struct {
		PromptTokens     int `json:"prompt_tokens"`
		CompletionTokens int `json:"completion_tokens"`
	} `json:"usage"`
}

type oaiResponsesAPI struct {
	Status string `json:"status"`
	Error  *struct {
		Code    string `json:"code"`
		Type    string `json:"type"`
		Message string `json:"message"`
	} `json:"error"`
	Output []struct {
		Type    string `json:"type"`
		Content []struct {
			Type    string `json:"type"`
			Text    string `json:"text"`
			Refusal string `json:"refusal"`
		} `json:"content"`
	} `json:"output"`
	Usage *struct {
		InputTokens  int `json:"input_tokens"`
		OutputTokens int `json:"output_tokens"`
	} `json:"usage"`
}

func (p *OpenAICompatible) complete(ctx context.Context, ep Endpoint, r rendered, maxTokens int) (completion, error) {
	if p.cfg.Protocol == ProtocolResponses {
		return p.completeResponses(ctx, ep, r, maxTokens)
	}
	return p.completeChatCompletions(ctx, ep, r, maxTokens)
}

func isTransientResponsesError(code, errType string) bool {
	switch code {
	case "server_is_overloaded", "rate_limit_exceeded", "server_error", "overloaded_error":
		return true
	}
	switch errType {
	case "service_unavailable_error", "rate_limit_error", "server_error", "overloaded_error":
		return true
	}
	return false
}

func (p *OpenAICompatible) completeResponses(ctx context.Context, ep Endpoint, r rendered, maxTokens int) (completion, error) {
	instructions := r.System
	body := map[string]any{
		"model":        ep.Model,
		"instructions": instructions,
		"input":        r.User,
		"store":        false,
	}
	switch p.cfg.Structured {
	case StructuredJSONSchema:
		body["text"] = map[string]any{
			"format": map[string]any{
				"type":   "json_schema",
				"name":   r.SchemaName,
				"schema": r.Schema,
				"strict": r.Strict && p.cfg.Strict,
			},
		}
	case StructuredJSONObject:
		body["instructions"] = instructions + jsonObjectSchemaPrompt + string(r.Schema)
		body["text"] = map[string]any{
			"format": map[string]any{"type": "json_object"},
		}
	}
	if p.cfg.ReasoningEffort != "" {
		body["reasoning"] = map[string]any{"effort": p.cfg.ReasoningEffort}
	}
	if maxTokens <= 0 {
		maxTokens = p.cfg.DefaultMaxTokens
	}
	body["max_output_tokens"] = maxTokens

	baseURL := p.cfg.BaseURL
	if ep.BaseURL != "" {
		baseURL = strings.TrimRight(ep.BaseURL, "/")
	}

	var resp oaiResponsesAPI
	if err := p.http.post(ctx, baseURL+"/responses",
		map[string]string{
			"Authorization": "Bearer " + p.cfg.APIKey,
			"User-Agent":    "miaoqia-aiplatform/0.2",
		}, body, &resp); err != nil {
		return completion{}, err
	}
	if resp.Status == "failed" || resp.Error != nil {
		code, errType, msg := "", "", "response failed"
		if resp.Error != nil {
			code, errType, msg = resp.Error.Code, resp.Error.Type, resp.Error.Message
		}
		if isTransientResponsesError(code, errType) {
			return completion{}, fmt.Errorf("%s: %w: %s (%s)", p.cfg.Vendor, ErrUnavailable, msg, code)
		}
		return completion{}, fmt.Errorf("%s: response failed: %s (%s)", p.cfg.Vendor, msg, code)
	}
	if resp.Usage == nil {
		return completion{}, fmt.Errorf("%s: response has no usage", p.cfg.Vendor)
	}
	res := completion{usage: ProviderUsage{InputTokens: resp.Usage.InputTokens, OutputTokens: resp.Usage.OutputTokens, Requests: 1, Reported: true}}
	if resp.Status != "" && resp.Status != "completed" {
		return res, fmt.Errorf("%s: %w: response status %q", p.cfg.Vendor, ErrInvalidOutput, resp.Status)
	}
	var parts []string
	for _, item := range resp.Output {
		if item.Type != "message" {
			continue
		}
		for _, c := range item.Content {
			switch c.Type {
			case "refusal":
				res.refused = true
				return res, nil
			case "output_text":
				if c.Text != "" {
					parts = append(parts, c.Text)
				}
			}
		}
	}
	if len(parts) == 0 {
		return res, fmt.Errorf("%s: %w: response has no output_text (status %q)", p.cfg.Vendor, ErrInvalidOutput, resp.Status)
	}
	res.content = strings.Join(parts, "")
	return res, nil
}

func (p *OpenAICompatible) completeChatCompletions(ctx context.Context, ep Endpoint, r rendered, maxTokens int) (completion, error) {
	system := r.System
	body := map[string]any{"model": ep.Model}
	switch p.cfg.Structured {
	case StructuredJSONSchema:
		body["response_format"] = map[string]any{
			"type":        "json_schema",
			"json_schema": map[string]any{"name": r.SchemaName, "schema": r.Schema, "strict": r.Strict && p.cfg.Strict},
		}
	case StructuredJSONObject:
		system += jsonObjectSchemaPrompt + string(r.Schema)
		body["response_format"] = map[string]any{"type": "json_object"}
	}
	body["messages"] = []chatMessage{{Role: "system", Content: system}, {Role: "user", Content: r.User}}
	if maxTokens <= 0 {
		maxTokens = p.cfg.DefaultMaxTokens
	}
	body[p.cfg.MaxTokensParam] = maxTokens

	baseURL := p.cfg.BaseURL
	if ep.BaseURL != "" {
		baseURL = strings.TrimRight(ep.BaseURL, "/")
	}

	var resp oaiResponse
	if err := p.http.post(ctx, baseURL+"/chat/completions",
		map[string]string{
			"Authorization": "Bearer " + p.cfg.APIKey,
			"User-Agent":    "miaoqia-aiplatform/0.2",
		}, body, &resp); err != nil {
		return completion{}, err
	}
	if resp.Usage == nil {
		// Without usage the call cannot be metered; it fails and the gateway charges the pre-call upper bound.
		return completion{}, fmt.Errorf("%s: response has no usage", p.cfg.Vendor)
	}
	res := completion{usage: ProviderUsage{InputTokens: resp.Usage.PromptTokens, OutputTokens: resp.Usage.CompletionTokens, Requests: 1, Reported: true}}
	if len(resp.Choices) == 0 {
		return res, fmt.Errorf("%s: response has no choices", p.cfg.Vendor)
	}
	c := resp.Choices[0]
	if (c.Message.Refusal != nil && *c.Message.Refusal != "") || c.FinishReason == "content_filter" {
		res.refused = true
		return res, nil
	}
	if c.Message.Content == nil {
		return res, fmt.Errorf("%s: %w: response has no content (finish_reason %q)", p.cfg.Vendor, ErrInvalidOutput, c.FinishReason)
	}
	res.content = *c.Message.Content
	return res, nil
}

// RequestOverheadFloor implements OverheadFloor.
func (p *OpenAICompatible) RequestOverheadFloor() int {
	return fixedTemplateBytes(p.cfg.Structured == StructuredJSONObject)
}

func (p *OpenAICompatible) Generate(ctx context.Context, ep Endpoint, req ProviderRequest) (json.RawMessage, ProviderUsage, error) {
	return generateWith(ctx, p.cfg.Vendor, p.complete, ep, req)
}

func (p *OpenAICompatible) Classify(ctx context.Context, ep Endpoint, req ProviderClassifyRequest) (ProviderDecision, ProviderUsage, error) {
	return decideWith(ctx, p.complete, ep, renderClassify(req), req.MaxOutputTokens, false)
}

func (p *OpenAICompatible) Score(ctx context.Context, ep Endpoint, req ProviderScoreRequest) (ProviderDecision, ProviderUsage, error) {
	return decideWith(ctx, p.complete, ep, renderScore(req), req.MaxOutputTokens, true)
}
