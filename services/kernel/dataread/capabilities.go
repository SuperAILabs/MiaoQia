package dataread

import (
	"context"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
)

// CapabilitiesReader reads the 4-metric runtime data coverage and source-health snapshot from data-api.
type CapabilitiesReader interface {
	ReadCapabilities(context.Context) (*dataapi.CapabilitiesRead, error)
}

var _ CapabilitiesReader = (*Client)(nil)

func (c *Client) ReadCapabilities(ctx context.Context) (*dataapi.CapabilitiesRead, error) {
	return invoke(ctx, c, "GetCapabilities", func(ctx context.Context) (*dataapi.CapabilitiesRead, error) {
		res, err := c.invoker.GetCapabilities(ctx, &dataapi.CapabilitiesRequest{})
		if err != nil || res == nil {
			return nil, err
		}
		if err := res.Validate(); err != nil {
			return nil, err
		}
		return res, nil
	})
}
