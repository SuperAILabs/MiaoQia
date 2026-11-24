package gateway

import (
	"fmt"
	"net/http"
	"strings"
)

// Vendor adapter names as used in the catalog's provider field (ADR-0015).
const (
	VendorDeepSeek         = "deepseek"
	VendorDoubao           = "doubao"
	VendorOpenAI           = "openai"
	VendorAnthropic        = "anthropic"
	VendorGoogle           = "google"
	VendorOpenAICompatible = "openai_compatible"
)

// openAICompatibleDefaults holds the vendors served by the shared OpenAI / OpenAI-compatible adapter.
// OpenAI and generic openai_compatible relays default to OpenAI Responses API (POST /responses) with
// strict json_schema; DeepSeek, Doubao, and Google default to legacy chat_completions until migrated
// (any vendor can switch via <VENDOR>_PROTOCOL=responses|chat_completions).
var openAICompatibleDefaults = []OpenAICompatibleConfig{
	{Vendor: VendorDeepSeek, BaseURL: "https://api.deepseek.com", Protocol: ProtocolChatCompletions, Structured: StructuredJSONObject, MaxTokensParam: "max_tokens"},
	{Vendor: VendorDoubao, BaseURL: "https://ark.cn-beijing.volces.com/api/v3", Protocol: ProtocolChatCompletions, Structured: StructuredJSONSchema, MaxTokensParam: "max_tokens"},
	{Vendor: VendorOpenAI, BaseURL: "https://api.openai.com/v1", Protocol: ProtocolResponses, Structured: StructuredJSONSchema, Strict: true, MaxTokensParam: "max_completion_tokens"},
	{Vendor: VendorGoogle, BaseURL: "https://generativelanguage.googleapis.com/v1beta/openai", Protocol: ProtocolChatCompletions, Structured: StructuredJSONSchema, MaxTokensParam: "max_tokens"},
	{Vendor: VendorOpenAICompatible, BaseURL: "", Protocol: ProtocolResponses, Structured: StructuredJSONSchema, Strict: true, MaxTokensParam: "max_tokens"},
}

const anthropicDefaultBaseURL = "https://api.anthropic.com"

// VendorProviders builds the adapters of the vendors whose API key is configured. config reads the
// subsystem configuration (in the platform binary, KEY resolves to the env var MIAOQIA_AI_PLATFORM_<KEY>):
//
//	<VENDOR>_API_KEY           API key; the vendor is registered only when set. Never committed to the repository.
//	<VENDOR>_BASE_URL          optional base URL override (another region, a proxy, or a private deployment);
//	                           required when OPENAI_COMPATIBLE_API_KEY is set.
//	<VENDOR>_PROTOCOL          optional wire protocol: responses or chat_completions
//	<VENDOR>_STRUCTURED        optional structured output mode: json_schema or json_object
//	<VENDOR>_STRICT            optional true or false: strict json_schema for the decision schemas
//	<VENDOR>_REASONING_EFFORT  optional reasoning.effort for Responses API (none|low|medium|high|xhigh|max)
//	<VENDOR>_MAX_TOKENS_PARAM  optional max_tokens or max_completion_tokens (for chat_completions)
//
// VENDOR is DEEPSEEK, DOUBAO, OPENAI, ANTHROPIC, GOOGLE or OPENAI_COMPATIBLE. A catalog endpoint whose
// provider is not registered makes New fail, so a missing key surfaces at startup rather than at the first call.
func VendorProviders(config func(string) string, client *http.Client) (map[string]Provider, error) {
	out := map[string]Provider{}
	for _, cfg := range openAICompatibleDefaults {
		prefix := strings.ToUpper(cfg.Vendor) + "_"
		if cfg.APIKey = config(prefix + "API_KEY"); cfg.APIKey == "" {
			continue
		}
		if v := config(prefix + "BASE_URL"); v != "" {
			cfg.BaseURL = v
		}
		if cfg.BaseURL == "" {
			return nil, fmt.Errorf("%s: %sBASE_URL is required when %sAPI_KEY is set", cfg.Vendor, prefix, prefix)
		}
		if v := config(prefix + "PROTOCOL"); v != "" {
			cfg.Protocol = v
		}
		if v := config(prefix + "STRUCTURED"); v != "" {
			cfg.Structured = v
		}
		if v := config(prefix + "REASONING_EFFORT"); v != "" {
			cfg.ReasoningEffort = v
		}
		if v := config(prefix + "MAX_TOKENS_PARAM"); v != "" {
			cfg.MaxTokensParam = v
		}
		switch v := config(prefix + "STRICT"); v {
		case "":
		case "true":
			cfg.Strict = true
		case "false":
			cfg.Strict = false
		default:
			return nil, fmt.Errorf("%s: %sSTRICT must be true or false, got %q", cfg.Vendor, prefix, v)
		}
		p, err := NewOpenAICompatible(cfg, client)
		if err != nil {
			return nil, err
		}
		out[cfg.Vendor] = p
	}
	if key := config("ANTHROPIC_API_KEY"); key != "" {
		base := anthropicDefaultBaseURL
		if v := config("ANTHROPIC_BASE_URL"); v != "" {
			base = v
		}
		p, err := NewAnthropic(AnthropicConfig{BaseURL: base, APIKey: key}, client)
		if err != nil {
			return nil, err
		}
		out[VendorAnthropic] = p
	}
	return out, nil
}
