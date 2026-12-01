package terrapod

import (
	"context"
	"fmt"
	"net/url"
	"strconv"
)

// VCSIdentityLink is a VCS account its owner declared may act as them on PR
// comments, capped by PinnedRoles. List and delete reach only the caller's own.
type VCSIdentityLink struct {
	ID          string   `json:"id"`
	Provider    string   `json:"provider"`
	Host        string   `json:"host"`
	VCSUserID   string   `json:"vcs-user-id"`
	VCSLogin    string   `json:"vcs-login"`
	PinnedRoles []string `json:"pinned-roles"`
	LinkedVia   string   `json:"linked-via"`
	LinkedAt    string   `json:"linked-at"`
}

// VCSIdentityHost is a (provider, host) pair a link can be declared on.
type VCSIdentityHost struct {
	Provider string `json:"provider"`
	Host     string `json:"host"`
}

// VCSAccount is the account a login resolves to, as a preview shows it.
type VCSAccount struct {
	Provider  string `json:"provider"`
	Host      string `json:"host"`
	VCSUserID string `json:"vcs-user-id"`
	VCSLogin  string `json:"vcs-login"`
	Name      string `json:"name"`
	AvatarURL string `json:"avatar-url"`
}

// CreateVCSIdentityLinkRequest declares a link. The server resolves VCSLogin to
// the account's immutable id; PinnedRoles must all be roles assigned to the caller
// now (not roles granted at sign-in by a claims rule).
type CreateVCSIdentityLinkRequest struct {
	Provider    string   `json:"provider"`
	Host        string   `json:"host"`
	VCSLogin    string   `json:"vcs-login"`
	PinnedRoles []string `json:"pinned-roles"`
}

const vcsIdentityLinksPath = "/api/v1/vcs-identity-links"

// ListVCSIdentityHosts returns every host a link can be declared on, paging
// through the whole collection.
func (c *Client) ListVCSIdentityHosts(ctx context.Context) ([]VCSIdentityHost, error) {
	resources, err := c.vcsIdentityAllPages(ctx, vcsIdentityLinksPath+"/hosts")
	if err != nil {
		return nil, err
	}
	out := make([]VCSIdentityHost, 0, len(resources))
	for i := range resources {
		out = append(out, VCSIdentityHost{
			Provider: GetStringAttr(&resources[i], "provider"),
			Host:     GetStringAttr(&resources[i], "host"),
		})
	}
	return out, nil
}

// PreviewVCSIdentityLink resolves a login to the account a declaration would
// link, without writing anything.
func (c *Client) PreviewVCSIdentityLink(ctx context.Context, provider, host, login string) (*VCSAccount, error) {
	body, err := MarshalResource("vcs-identity-links", map[string]any{
		"provider":  provider,
		"host":      host,
		"vcs-login": login,
	}, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal preview vcs-identity-link: %w", err)
	}
	data, err := c.Post(ctx, vcsIdentityLinksPath+"/preview", body)
	if err != nil {
		return nil, err
	}
	res, err := ParseResource(data)
	if err != nil {
		return nil, fmt.Errorf("parse vcs-account response: %w", err)
	}
	return &VCSAccount{
		Provider:  GetStringAttr(res, "provider"),
		Host:      GetStringAttr(res, "host"),
		VCSUserID: GetStringAttr(res, "vcs-user-id"),
		VCSLogin:  GetStringAttr(res, "vcs-login"),
		Name:      GetStringAttr(res, "name"),
		AvatarURL: GetStringAttr(res, "avatar-url"),
	}, nil
}

// CreateVCSIdentityLink declares a link. Only a session or an interactive token
// may; an account someone else already linked is a *ConflictError.
func (c *Client) CreateVCSIdentityLink(ctx context.Context, req CreateVCSIdentityLinkRequest) (*VCSIdentityLink, error) {
	body, err := MarshalResource("vcs-identity-links", map[string]any{
		"provider":     req.Provider,
		"host":         req.Host,
		"vcs-login":    req.VCSLogin,
		"pinned-roles": req.PinnedRoles,
	}, nil)
	if err != nil {
		return nil, fmt.Errorf("marshal create vcs-identity-link: %w", err)
	}
	data, err := c.Post(ctx, vcsIdentityLinksPath, body)
	if err != nil {
		return nil, err
	}
	res, err := ParseResource(data)
	if err != nil {
		return nil, fmt.Errorf("parse vcs-identity-link response: %w", err)
	}
	return vcsIdentityLinkFromResource(res), nil
}

// ListVCSIdentityLinks returns one page of the caller's own links (the whole
// list when the server is not asked to page).
func (c *Client) ListVCSIdentityLinks(ctx context.Context) ([]VCSIdentityLink, error) {
	data, err := c.Get(ctx, vcsIdentityLinksPath)
	if err != nil {
		return nil, err
	}
	return vcsIdentityLinksFromList(data)
}

// ListAllVCSIdentityLinks pages through every one of the caller's own links.
func (c *Client) ListAllVCSIdentityLinks(ctx context.Context) ([]VCSIdentityLink, error) {
	resources, err := c.vcsIdentityAllPages(ctx, vcsIdentityLinksPath)
	if err != nil {
		return nil, err
	}
	out := make([]VCSIdentityLink, 0, len(resources))
	for i := range resources {
		out = append(out, *vcsIdentityLinkFromResource(&resources[i]))
	}
	return out, nil
}

// vcsIdentityAllPages loops on meta.total-pages, or until a short page when the
// server sends no meta.
func (c *Client) vcsIdentityAllPages(ctx context.Context, path string) ([]Resource, error) {
	const pageSize = 100
	var all []Resource
	for page := 1; ; page++ {
		q := url.Values{}
		q.Set("page[number]", strconv.Itoa(page))
		q.Set("page[size]", strconv.Itoa(pageSize))
		data, err := c.Get(ctx, path+"?"+q.Encode())
		if err != nil {
			return nil, err
		}
		resources, err := ParseResourceList(data)
		if err != nil {
			return nil, err
		}
		all = append(all, resources...)
		meta, _ := parseListMeta(data)
		if meta.TotalPages > 0 {
			if page >= meta.TotalPages {
				break
			}
		} else if len(resources) < pageSize {
			break
		}
	}
	return all, nil
}

// DeleteVCSIdentityLink revokes one of the caller's own links. Anyone else's
// link answers *NotFoundError, the same as a missing one.
func (c *Client) DeleteVCSIdentityLink(ctx context.Context, id string) error {
	return c.Delete(ctx, vcsIdentityLinksPath+"/"+url.PathEscape(id))
}

func vcsIdentityLinksFromList(data []byte) ([]VCSIdentityLink, error) {
	resources, err := ParseResourceList(data)
	if err != nil {
		return nil, err
	}
	out := make([]VCSIdentityLink, 0, len(resources))
	for i := range resources {
		out = append(out, *vcsIdentityLinkFromResource(&resources[i]))
	}
	return out, nil
}

func vcsIdentityLinkFromResource(res *Resource) *VCSIdentityLink {
	return &VCSIdentityLink{
		ID:          res.ID,
		Provider:    GetStringAttr(res, "provider"),
		Host:        GetStringAttr(res, "host"),
		VCSUserID:   GetStringAttr(res, "vcs-user-id"),
		VCSLogin:    GetStringAttr(res, "vcs-login"),
		PinnedRoles: GetListAttr(res, "pinned-roles"),
		LinkedVia:   GetStringAttr(res, "linked-via"),
		LinkedAt:    GetStringAttr(res, "linked-at"),
	}
}
