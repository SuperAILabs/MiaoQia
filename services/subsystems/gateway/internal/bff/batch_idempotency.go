package bff

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

var idempotencyKeyRE = regexp.MustCompile(`^[A-Za-z0-9_-]{16,128}$`)

func validateBatchIdempotencyKey(raw string) (string, bool, error) {
	if raw == "" {
		return requestKey(""), false, nil
	}
	if !idempotencyKeyRE.MatchString(raw) {
		return "", false, &Error{
			Status: 400,
			Code:   "invalid_idempotency_key",
			Detail: "Idempotency-Key 须为 16-128 位字母、数字、下划线或连字符",
		}
	}
	return raw, true, nil
}

// deriveSubKey 为批量请求中的每个目标项生成确定性的 51 字符子幂等键，避免 commerce_view_attempts 自冲突 409。
func deriveSubKey(parentKey, operation, targetID string) string {
	h := sha256.New()
	h.Write([]byte(parentKey))
	h.Write([]byte{0})
	h.Write([]byte(operation))
	h.Write([]byte{0})
	h.Write([]byte(targetID))
	sum := h.Sum(nil)
	return "s1-" + hex.EncodeToString(sum[:24])
}

func payloadFingerprint(canonicalPayload any) (string, error) {
	raw, err := json.Marshal(canonicalPayload)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:]), nil
}

type batchAttemptMemKey struct {
	Tenant    string
	Actor     string
	Operation string
	Key       string
}

// checkBatchParentAttempt 登记或核对父请求幂等键与规范化请求体指纹；同 Key 换请求体返回 409 idempotency_conflict。
func (s *Service) checkBatchParentAttempt(ctx context.Context, rc reqctx.Context, operation, parentKey string, canonicalPayload any) error {
	fp, err := payloadFingerprint(canonicalPayload)
	if err != nil {
		return err
	}
	if s.DB != nil {
		lockKey, err := payloadFingerprint([]string{"gw_batch", rc.Tenant, rc.Principal.ID, operation, parentKey})
		if err != nil {
			return err
		}
		return s.DB.Tx(ctx, func(tx pgx.Tx) error {
			if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))`, lockKey); err != nil {
				return err
			}
			var prior string
			err := tx.QueryRow(ctx, `
				SELECT fingerprint
				FROM gw_batch_attempts
				WHERE actor = $1 AND operation = $2 AND request_key = $3`,
				rc.Principal.ID, operation, parentKey,
			).Scan(&prior)
			switch {
			case err == nil:
				if prior != fp {
					return &Error{Status: 409, Code: "idempotency_conflict", Detail: "同一 Idempotency-Key 不得用于不同的请求内容"}
				}
				return nil
			case !errors.Is(err, pgx.ErrNoRows):
				return err
			}
			_, err = tx.Exec(ctx, `
				INSERT INTO gw_batch_attempts (tenant_id, actor, operation, request_key, fingerprint)
				VALUES ($1, $2, $3, $4, $5)`,
				rc.Tenant, rc.Principal.ID, operation, parentKey, fp,
			)
			return err
		})
	}

	k := batchAttemptMemKey{Tenant: rc.Tenant, Actor: rc.Principal.ID, Operation: operation, Key: parentKey}
	s.batchAttemptMu.Lock()
	defer s.batchAttemptMu.Unlock()
	if s.batchAttemptMem == nil {
		s.batchAttemptMem = make(map[batchAttemptMemKey]string)
	}
	if prior, ok := s.batchAttemptMem[k]; ok {
		if prior != fp {
			return &Error{Status: 409, Code: "idempotency_conflict", Detail: "同一 Idempotency-Key 不得用于不同的请求内容"}
		}
		return nil
	}
	s.batchAttemptMem[k] = fp
	return nil
}

const (
	batchReplayTTL     = 60 * time.Second
	batchReplayMaxSize = 512
)

type batchReplayCacheKey struct {
	Tenant      string
	Actor       string
	Operation   string
	Key         string
	Fingerprint string
}

type batchReplayEntry struct {
	Value     any
	ExpiresAt time.Time
}

func (s *Service) getBatchReplay(rc reqctx.Context, operation, parentKey string, canonicalPayload any) (any, string, bool) {
	fp, err := payloadFingerprint(canonicalPayload)
	if err != nil {
		return nil, "", false
	}
	now := s.now()
	k := batchReplayCacheKey{
		Tenant:      rc.Tenant,
		Actor:       rc.Principal.ID,
		Operation:   operation,
		Key:         parentKey,
		Fingerprint: fp,
	}
	s.batchReplayMu.Lock()
	defer s.batchReplayMu.Unlock()
	if s.batchReplayCache == nil {
		return nil, fp, false
	}
	ent, ok := s.batchReplayCache[k]
	if !ok {
		return nil, fp, false
	}
	if !now.Before(ent.ExpiresAt) {
		delete(s.batchReplayCache, k)
		return nil, fp, false
	}
	return ent.Value, fp, true
}

func (s *Service) putBatchReplay(rc reqctx.Context, operation, parentKey, fp string, val any) {
	if fp == "" || val == nil {
		return
	}
	now := s.now()
	k := batchReplayCacheKey{
		Tenant:      rc.Tenant,
		Actor:       rc.Principal.ID,
		Operation:   operation,
		Key:         parentKey,
		Fingerprint: fp,
	}
	s.batchReplayMu.Lock()
	defer s.batchReplayMu.Unlock()
	if s.batchReplayCache == nil {
		s.batchReplayCache = make(map[batchReplayCacheKey]batchReplayEntry)
	}
	if len(s.batchReplayCache) >= batchReplayMaxSize {
		for ek, ev := range s.batchReplayCache {
			if !now.Before(ev.ExpiresAt) {
				delete(s.batchReplayCache, ek)
			}
		}
		if len(s.batchReplayCache) >= batchReplayMaxSize {
			for ek := range s.batchReplayCache {
				delete(s.batchReplayCache, ek)
				break
			}
		}
	}
	s.batchReplayCache[k] = batchReplayEntry{
		Value:     val,
		ExpiresAt: now.Add(batchReplayTTL),
	}
}
