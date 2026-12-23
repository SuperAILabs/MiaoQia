package app

import (
	"sync"
	"time"

	"golang.org/x/sync/singleflight"
)

const (
	// Tenant/org_unit checks (t.resource == "") evaluate purely over live PostgreSQL
	// session tuples (TenantVersion/MemberVersion/Roles/UnitRoles/chain), so any mutation
	// invalidates the cache key instantly while avoiding 60s cross-Pacific OpenFGA TLS stalls.
	defaultAuthzCacheTTL = 15 * time.Minute
	defaultAuthzCacheMax = 4096
)

type authzCacheEntry struct {
	allowed   bool
	expiresAt time.Time
}

type authzCache struct {
	mu      sync.Mutex
	flight  singleflight.Group
	ttl     time.Duration
	maxSize int
	now     func() time.Time
	entries map[string]authzCacheEntry
}

func newAuthzCache(ttl time.Duration, maxSize int, now func() time.Time) *authzCache {
	if ttl <= 0 {
		ttl = defaultAuthzCacheTTL
	}
	if maxSize <= 0 {
		maxSize = defaultAuthzCacheMax
	}
	if now == nil {
		now = time.Now
	}
	return &authzCache{
		ttl:     ttl,
		maxSize: maxSize,
		now:     now,
		entries: make(map[string]authzCacheEntry),
	}
}

func (c *authzCache) get(key string) (bool, bool) {
	if c == nil || key == "" {
		return false, false
	}
	now := c.now()
	c.mu.Lock()
	defer c.mu.Unlock()
	ent, ok := c.entries[key]
	if !ok {
		return false, false
	}
	if !now.Before(ent.expiresAt) {
		delete(c.entries, key)
		return false, false
	}
	return ent.allowed, true
}

func (c *authzCache) set(key string, allowed bool) {
	if c == nil || key == "" {
		return
	}
	now := c.now()
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, exists := c.entries[key]; !exists && len(c.entries) >= c.maxSize {
		for k, v := range c.entries {
			if !now.Before(v.expiresAt) {
				delete(c.entries, k)
			}
		}
		if len(c.entries) >= c.maxSize {
			drop := len(c.entries) / 2
			if drop < 1 {
				drop = 1
			}
			for k := range c.entries {
				delete(c.entries, k)
				drop--
				if drop == 0 {
					break
				}
			}
		}
	}
	c.entries[key] = authzCacheEntry{
		allowed:   allowed,
		expiresAt: now.Add(c.ttl),
	}
}
