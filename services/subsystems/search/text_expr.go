package search

import (
	"errors"
	"fmt"
	"strings"
	"unicode"
)

const (
	MaxTextExprDepth = 8
	MaxTextExprNodes = 64
)

var (
	textSearchFields = []string{
		"title^3",
		"lot_names^2",
		"item_names^2",
		"brands^2",
		"search_keywords^2",
		"semantic_tags^2",
		"flexible_attributes^1.5",
		"requirements^1.5",
		"buyer",
		"winners",
		"candidates",
		"decision_brief",
		"scopes",
		"item_specs",
		"text",
	}
)

// TextExprNode is a node in a parsed boolean full-text query AST.
type TextExprNode struct {
	Op       string          // "term", "phrase", "and", "or", "not"
	Value    string          // set for "term" and "phrase"
	Children []*TextExprNode // set for "and", "or", "not"
}

type textTokenKind int

const (
	tokWord textTokenKind = iota
	tokPhrase
	tokLParen
	tokRParen
	tokAnd
	tokOr
	tokNot
)

type textToken struct {
	kind  textTokenKind
	value string
}

// NormalizeFullwidthQueryPunctuation converts common CJK full-width boolean
// syntax punctuation and quotes into their ASCII equivalents.
func NormalizeFullwidthQueryPunctuation(raw string) string {
	var b strings.Builder
	b.Grow(len(raw))
	for _, r := range raw {
		switch r {
		case '（':
			b.WriteByte('(')
		case '）':
			b.WriteByte(')')
		case '“', '”':
			b.WriteByte('"')
		case '｜':
			b.WriteByte('|')
		case '＆':
			b.WriteByte('&')
		case '！':
			b.WriteByte('!')
		case '\u3000':
			b.WriteByte(' ')
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

func tokenizeTextExpr(raw string) ([]textToken, error) {
	s := NormalizeFullwidthQueryPunctuation(raw)
	runes := []rune(s)
	n := len(runes)
	tokens := make([]textToken, 0, 8)

	i := 0
	for i < n {
		r := runes[i]
		if unicode.IsSpace(r) {
			i++
			continue
		}
		switch r {
		case '(':
			tokens = append(tokens, textToken{kind: tokLParen, value: "("})
			i++
		case ')':
			tokens = append(tokens, textToken{kind: tokRParen, value: ")"})
			i++
		case '|':
			if i+1 < n && runes[i+1] == '|' {
				i += 2
			} else {
				i++
			}
			tokens = append(tokens, textToken{kind: tokOr, value: "OR"})
		case '&':
			if i+1 < n && runes[i+1] == '&' {
				i += 2
				tokens = append(tokens, textToken{kind: tokAnd, value: "AND"})
			} else {
				// Single '&' treated as part of a company/model token if adjacent, or standalone skipped cleanly.
				start := i
				for i < n && !unicode.IsSpace(runes[i]) && runes[i] != '(' && runes[i] != ')' && runes[i] != '|' && runes[i] != '"' {
					i++
				}
				word := string(runes[start:i])
				if word != "&" {
					tokens = append(tokens, textToken{kind: tokWord, value: word})
				}
			}
		case '!':
			i++
			if i < n && !unicode.IsSpace(runes[i]) && runes[i] != ')' {
				tokens = append(tokens, textToken{kind: tokNot, value: "!"})
			}
		case '-':
			i++
			if i < n && !unicode.IsSpace(runes[i]) && runes[i] != ')' {
				tokens = append(tokens, textToken{kind: tokNot, value: "-"})
			}
		case '"':
			i++
			start := i
			for i < n && runes[i] != '"' {
				i++
			}
			if i >= n {
				return nil, errors.New("unclosed quoted phrase in text query")
			}
			phrase := strings.TrimSpace(string(runes[start:i]))
			i++
			if phrase == "" {
				return nil, errors.New("empty quoted phrase in text query")
			}
			tokens = append(tokens, textToken{kind: tokPhrase, value: phrase})
		default:
			start := i
			for i < n {
				cur := runes[i]
				if unicode.IsSpace(cur) || cur == '(' || cur == ')' || cur == '|' || cur == '"' {
					break
				}
				if cur == '&' && i+1 < n && runes[i+1] == '&' {
					break
				}
				i++
			}
			word := string(runes[start:i])
			switch word {
			case "AND":
				tokens = append(tokens, textToken{kind: tokAnd, value: word})
			case "OR":
				tokens = append(tokens, textToken{kind: tokOr, value: word})
			case "NOT":
				tokens = append(tokens, textToken{kind: tokNot, value: word})
			default:
				tokens = append(tokens, textToken{kind: tokWord, value: word})
			}
		}
	}
	return tokens, nil
}

type textExprParser struct {
	tokens []textToken
	pos    int
	nodes  int
}

func (p *textExprParser) nextNode(op string, val string, children ...*TextExprNode) (*TextExprNode, error) {
	p.nodes++
	if p.nodes > MaxTextExprNodes {
		return nil, fmt.Errorf("text query exceeds maximum complexity (%d clauses)", MaxTextExprNodes)
	}
	return &TextExprNode{Op: op, Value: val, Children: children}, nil
}

func (p *textExprParser) peek() (textToken, bool) {
	if p.pos >= len(p.tokens) {
		return textToken{}, false
	}
	return p.tokens[p.pos], true
}

func (p *textExprParser) parseOr(depth int) (*TextExprNode, error) {
	if depth > MaxTextExprDepth {
		return nil, fmt.Errorf("text query exceeds maximum nesting depth (%d)", MaxTextExprDepth)
	}
	left, err := p.parseAnd(depth)
	if err != nil {
		return nil, err
	}
	children := []*TextExprNode{left}
	for {
		tok, ok := p.peek()
		if !ok || tok.kind != tokOr {
			break
		}
		p.pos++
		right, err := p.parseAnd(depth)
		if err != nil {
			return nil, err
		}
		children = append(children, right)
	}
	if len(children) == 1 {
		return children[0], nil
	}
	return p.nextNode("or", "", children...)
}

func (p *textExprParser) parseAnd(depth int) (*TextExprNode, error) {
	left, err := p.parseUnary(depth)
	if err != nil {
		return nil, err
	}
	children := []*TextExprNode{left}
	for {
		tok, ok := p.peek()
		if !ok || tok.kind == tokRParen || tok.kind == tokOr {
			break
		}
		if tok.kind == tokAnd {
			p.pos++
			right, err := p.parseUnary(depth)
			if err != nil {
				return nil, err
			}
			children = append(children, right)
			continue
		}
		// Implicit juxtaposition acts as AND when followed by a valid unary start.
		if tok.kind == tokWord || tok.kind == tokPhrase || tok.kind == tokLParen || tok.kind == tokNot {
			right, err := p.parseUnary(depth)
			if err != nil {
				return nil, err
			}
			children = append(children, right)
			continue
		}
		return nil, fmt.Errorf("unexpected operator %q in text query", tok.value)
	}
	if len(children) == 1 {
		return children[0], nil
	}
	return p.nextNode("and", "", children...)
}

func (p *textExprParser) parseUnary(depth int) (*TextExprNode, error) {
	tok, ok := p.peek()
	if !ok {
		return nil, errors.New("unexpected end of text query")
	}
	if tok.kind == tokNot {
		p.pos++
		child, err := p.parseUnary(depth)
		if err != nil {
			return nil, err
		}
		return p.nextNode("not", "", child)
	}
	return p.parsePrimary(depth)
}

func (p *textExprParser) parsePrimary(depth int) (*TextExprNode, error) {
	tok, ok := p.peek()
	if !ok {
		return nil, errors.New("unexpected end of text query")
	}
	switch tok.kind {
	case tokLParen:
		p.pos++
		if nxt, has := p.peek(); has && nxt.kind == tokRParen {
			return nil, errors.New("empty parentheses in text query")
		}
		inner, err := p.parseOr(depth + 1)
		if err != nil {
			return nil, err
		}
		closeTok, ok := p.peek()
		if !ok || closeTok.kind != tokRParen {
			return nil, errors.New("unclosed '(' in text query")
		}
		p.pos++
		return inner, nil
	case tokWord:
		p.pos++
		return p.nextNode("term", tok.value)
	case tokPhrase:
		p.pos++
		return p.nextNode("phrase", tok.value)
	case tokRParen:
		return nil, errors.New("unexpected ')' in text query")
	case tokAnd, tokOr:
		return nil, fmt.Errorf("unexpected operator %q without left operand in text query", tok.value)
	default:
		return nil, fmt.Errorf("unexpected token %q in text query", tok.value)
	}
}

// ParseTextExpr parses a boolean full-text query supporting parentheses,
// OR/|/||, AND/&&/whitespace, unary NOT/-/!, and quoted phrases "...".
// Returns (nil, nil) when raw is empty/whitespace.
func ParseTextExpr(raw string) (*TextExprNode, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	tokens, err := tokenizeTextExpr(raw)
	if err != nil {
		return nil, err
	}
	if len(tokens) == 0 {
		return nil, nil
	}
	parser := &textExprParser{tokens: tokens}
	root, err := parser.parseOr(1)
	if err != nil {
		return nil, err
	}
	if tok, ok := parser.peek(); ok {
		return nil, fmt.Errorf("unexpected trailing token %q in text query", tok.value)
	}
	return root, nil
}

// CompileTextExprOpenSearch lowers a parsed TextExprNode AST into OpenSearch
// bool/multi_match/identifier DSL.
func CompileTextExprOpenSearch(node *TextExprNode) any {
	return compileTextExprOpenSearch(node, false)
}

func compileTextExprOpenSearch(node *TextExprNode, negated bool) any {
	if node == nil {
		return nil
	}
	switch node.Op {
	case "term":
		if negated {
			return buildSingleTextClauseRaw(node.Value)
		}
		return buildSingleTextClause(node.Value)
	case "phrase":
		if negated {
			return buildPhraseTextClauseRaw(node.Value)
		}
		return buildPhraseTextClause(node.Value)
	case "not":
		if len(node.Children) == 0 {
			return nil
		}
		return map[string]any{
			"bool": map[string]any{
				"must_not": []any{compileTextExprOpenSearch(node.Children[0], true)},
			},
		}
	case "and":
		must := make([]any, 0, len(node.Children))
		mustNot := make([]any, 0)
		for _, ch := range node.Children {
			if ch != nil && ch.Op == "not" && len(ch.Children) == 1 {
				mustNot = append(mustNot, compileTextExprOpenSearch(ch.Children[0], true))
				continue
			}
			must = append(must, compileTextExprOpenSearch(ch, negated))
		}
		boolBody := map[string]any{}
		if len(must) > 0 {
			boolBody["must"] = must
		}
		if len(mustNot) > 0 {
			boolBody["must_not"] = mustNot
		}
		return map[string]any{"bool": boolBody}
	case "or":
		should := make([]any, 0, len(node.Children))
		for _, ch := range node.Children {
			should = append(should, compileTextExprOpenSearch(ch, negated))
		}
		return map[string]any{
			"bool": map[string]any{
				"should":               should,
				"minimum_should_match": 1,
			},
		}
	default:
		return nil
	}
}

func buildPhraseTextClauseRaw(phrase string) any {
	multiMatch := map[string]any{"multi_match": map[string]any{
		"query":  phrase,
		"fields": textSearchFields,
		"type":   "phrase",
	}}
	return map[string]any{"bool": map[string]any{
		"should":               []any{multiMatch, termCaseInsensitive("identifiers", phrase)},
		"minimum_should_match": 1,
	}}
}

func buildPhraseTextClause(phrase string) any {
	aliases, excludes, isBrand := PositiveTextQuery(phrase)
	if len(aliases) <= 1 && len(excludes) == 0 {
		return buildPhraseTextClauseRaw(phrase)
	}
	phraseLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(phrase)))
	should := make([]any, 0, len(aliases)*2)
	for _, alias := range aliases {
		if isBrand {
			should = append(should, termCaseInsensitive("brands.raw", alias))
		}
		if strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) != phraseLow && IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		mm := map[string]any{"multi_match": map[string]any{
			"query":  alias,
			"fields": textSearchFields,
			"type":   "phrase",
		}}
		should = append(should, wrapAliasWithPrefixExcludes(mm, alias, excludes, textSearchFields))
	}
	should = append(should, termCaseInsensitive("identifiers", phrase))
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}

// EvalTextExpr evaluates a parsed AST against a leaf predicate.
func EvalTextExpr(node *TextExprNode, matchLeaf func(value string, isPhrase bool) bool) bool {
	if node == nil {
		return true
	}
	switch node.Op {
	case "term":
		return matchLeaf(node.Value, false)
	case "phrase":
		return matchLeaf(node.Value, true)
	case "not":
		if len(node.Children) == 0 {
			return true
		}
		return !EvalTextExpr(node.Children[0], matchLeaf)
	case "and":
		for _, ch := range node.Children {
			if !EvalTextExpr(ch, matchLeaf) {
				return false
			}
		}
		return true
	case "or":
		for _, ch := range node.Children {
			if EvalTextExpr(ch, matchLeaf) {
				return true
			}
		}
		return false
	default:
		return false
	}
}

// SplitKeywordsAny parses keywords_any entries while supporting top-level
// OR/| splitting and rejecting boolean operators (, ), AND, NOT, unary -/!.
func SplitKeywordsAny(items []string) ([]string, error) {
	if len(items) == 0 {
		return nil, nil
	}
	out := make([]string, 0, len(items))
	for _, raw := range items {
		if strings.TrimSpace(raw) == "" {
			continue
		}
		tokens, err := tokenizeTextExpr(raw)
		if err != nil {
			return nil, fmt.Errorf("keywords_any invalid expression: %w", err)
		}
		var current []string
		flush := func() error {
			if len(current) == 0 {
				return errors.New("keywords_any cannot contain empty OR branch")
			}
			out = append(out, strings.Join(current, " "))
			current = current[:0]
			return nil
		}
		for _, tok := range tokens {
			switch tok.kind {
			case tokLParen, tokRParen, tokAnd, tokNot:
				return nil, fmt.Errorf("keywords_any does not allow boolean operator %q; use text for compound boolean queries", tok.value)
			case tokOr:
				if err := flush(); err != nil {
					return nil, err
				}
			case tokWord, tokPhrase:
				current = append(current, tok.value)
			}
		}
		if err := flush(); err != nil {
			return nil, err
		}
	}
	return out, nil
}
