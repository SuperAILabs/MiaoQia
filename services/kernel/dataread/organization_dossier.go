package dataread

import (
	"context"
	"errors"
	"strings"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
)

// OrganizationDossierReader reads rights-filtered public organization dossiers and search profiles from entity-graph via data-api.
type OrganizationDossierReader interface {
	ReadOrganizationDossier(context.Context, dataapi.OrganizationDossierRequest) (*dataapi.OrganizationDossierRead, error)
	LookupOrganizations(context.Context, dataapi.OrganizationLookupRequest) (*dataapi.OrganizationLookupRead, error)
}

var _ OrganizationDossierReader = (*Client)(nil)

func (c *Client) ReadOrganizationDossier(ctx context.Context, request dataapi.OrganizationDossierRequest) (*dataapi.OrganizationDossierRead, error) {
	if err := validateBasis(request.Basis); err != nil {
		return nil, err
	}
	if err := request.Validate(); err != nil {
		return nil, err
	}
	return invoke(ctx, c, "GetOrganizationDossier", func(ctx context.Context) (*dataapi.OrganizationDossierRead, error) {
		raw, err := c.invoker.GetOrganizationDossier(ctx, &request)
		if err != nil {
			return nil, err
		}
		if raw.IsNull() {
			return nil, nil
		}
		value := raw.Value
		if err := value.Validate(); err != nil {
			return nil, err
		}
		if !equalBasis(request.Basis, value.Basis) || value.RequestedOrgID != request.OrgID || strings.TrimSpace(value.Name) == "" {
			return nil, errMismatch
		}
		if reg, ok := value.Registration.Get(); ok && !validUSCCChecksum(reg.Uscc) {
			return nil, errMismatch
		}
		if value.RegistryConfirmed {
			if uscc, ok := value.Uscc.Get(); ok && !validUSCCChecksum(uscc) {
				return nil, errMismatch
			}
		}
		return &value, nil
	})
}

func (c *Client) LookupOrganizations(ctx context.Context, request dataapi.OrganizationLookupRequest) (*dataapi.OrganizationLookupRead, error) {
	if err := request.Validate(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(request.Query.Or("")) == "" &&
		strings.TrimSpace(request.Name.Or("")) == "" &&
		strings.TrimSpace(request.Uscc.Or("")) == "" {
		return nil, errors.New("data-api organization lookup requires query, name, or uscc")
	}
	return invoke(ctx, c, "LookupOrganizations", func(ctx context.Context) (*dataapi.OrganizationLookupRead, error) {
		res, err := c.invoker.LookupOrganizations(ctx, &request)
		if err != nil || res == nil {
			return nil, err
		}
		if err := res.Validate(); err != nil {
			return nil, err
		}
		for _, item := range res.Items {
			if strings.TrimSpace(item.Name) == "" {
				return nil, errMismatch
			}
			if item.RegistryConfirmed {
				if uscc, ok := item.Uscc.Get(); ok && !validUSCCChecksum(uscc) {
					return nil, errMismatch
				}
			}
		}
		return res, nil
	})
}
