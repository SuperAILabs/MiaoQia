package bff

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestWS6GetNoticeMapsSourceRightsDeniedTo403(t *testing.T) {
	user := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_1", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_1", Kind: "user"}})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	asOf := time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC)
	pub := stubNoticePublic{readFn: func(context.Context, string, api.Basis) (*api.NoticeData, error) {
		return nil, fmt.Errorf("%w: revoked source", api.ErrSourceRightsDenied)
	}}
	svc := &Service{
		Authz:        allow,
		Public:       pub,
		Evidence:     api.NotWiredEvidence{},
		Entitlements: &stubEntitlements{covered: true},
		Meter:        stubMeter{},
		Now:          func() time.Time { return asOf },
	}
	code, c := status(t, func() error {
		_, err := svc.GetNotice(user, "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA", "current", "req-ws6")
		return err
	}())
	if code != 403 || c != "source_rights_denied" {
		t.Fatalf("expected 403 source_rights_denied, got %d %q", code, c)
	}
}
