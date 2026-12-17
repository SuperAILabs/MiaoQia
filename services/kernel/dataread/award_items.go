package dataread

import (
	"context"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
)

// AwardItemSearcher searches comparable SKU quote records and quantile groups via data-api.
type AwardItemSearcher interface {
	SearchAwardItems(context.Context, dataapi.AwardItemSearchRequest) (*dataapi.AwardItemSearchRead, error)
}

var _ AwardItemSearcher = (*Client)(nil)

func (c *Client) SearchAwardItems(ctx context.Context, req dataapi.AwardItemSearchRequest) (*dataapi.AwardItemSearchRead, error) {
	return invoke(ctx, c, "SearchAwardItems", func(ctx context.Context) (*dataapi.AwardItemSearchRead, error) {
		res, err := c.invoker.SearchAwardItems(ctx, &req)
		if err != nil || res == nil {
			return nil, err
		}
		if err := res.Validate(); err != nil {
			return nil, err
		}
		return res, nil
	})
}
