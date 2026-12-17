package dataplane

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

const sectionCursorV2Prefix = "v2:"

type sectionPageCursor struct {
	Digest  string `json:"d"`
	Offset  int    `json:"o"`
	LastKey string `json:"k,omitempty"`
	LastID  string `json:"i,omitempty"`
}

func stringField(item map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := item[k]; ok && v != nil {
			if s, ok := v.(string); ok && s != "" {
				return s
			}
			if n, ok := v.(int); ok {
				return strconv.Itoa(n)
			}
			if n, ok := v.(int64); ok {
				return strconv.FormatInt(n, 10)
			}
			if n, ok := v.(float64); ok {
				return strconv.FormatFloat(n, 'f', -1, 64)
			}
		}
	}
	return ""
}

func sectionItemIdentity(section string, item map[string]any) (sortKey, itemID, contentDigest string) {
	raw, _ := json.Marshal(item)
	sum := sha256.Sum256(raw)
	contentDigest = hex.EncodeToString(sum[:8])

	switch section {
	case "notice_timeline":
		itemID = stringField(item, "notice_id", "id")
		sortKey = stringField(item, "effective_published_at", "published_at", "observed_at")
	case "lots":
		itemID = stringField(item, "lot_key", "lot_id", "lot_no", "title", "id")
		sortKey = stringField(item, "lot_key", "lot_no", "title")
	case "parent_projects":
		itemID = stringField(item, "project_id", "id")
		sortKey = stringField(item, "relation_type") + "\x00" + itemID
	case "bid_schedule":
		itemID = stringField(item, "milestone", "stage", "notice_id", "id")
		sortKey = stringField(item, "at", "time", "deadline")
	case "won_history", "procured_history":
		itemID = stringField(item, "project_id", "notice_id", "id", "title")
		sortKey = stringField(item, "published_at", "observed_at", "first_published_at")
	case "supplied_brands":
		itemID = stringField(item, "brand", "name", "id")
		sortKey = itemID
	default:
		itemID = stringField(item, "id", "notice_id", "project_id", "lot_key", "org_id", "name", "title")
		sortKey = stringField(item, "effective_published_at", "published_at", "observed_at", "at")
	}
	if itemID == "" {
		itemID = "h:" + contentDigest
	}
	return sortKey, itemID, contentDigest
}

func sectionItemsDigest(section string, items []map[string]any) string {
	h := sha256.New()
	h.Write([]byte(section))
	for _, it := range items {
		_, id, csum := sectionItemIdentity(section, it)
		h.Write([]byte{0})
		h.Write([]byte(id))
		h.Write([]byte{0})
		h.Write([]byte(csum))
	}
	sum := h.Sum(nil)
	return hex.EncodeToString(sum[:8])
}

func encodeSectionPageCursor(c sectionPageCursor) (string, error) {
	raw, err := json.Marshal(c)
	if err != nil {
		return "", err
	}
	return sectionCursorV2Prefix + base64.RawURLEncoding.EncodeToString(raw), nil
}

func decodeSectionPageCursor(cursor string) (offset int, v2 *sectionPageCursor, err error) {
	if cursor == "" {
		return 0, nil, nil
	}
	if strings.HasPrefix(cursor, sectionCursorV2Prefix) {
		raw, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(cursor, sectionCursorV2Prefix))
		if err != nil {
			return 0, nil, fmt.Errorf("dataplane：分区游标无效")
		}
		var c sectionPageCursor
		if err := json.Unmarshal(raw, &c); err != nil || c.Offset < 0 {
			return 0, nil, fmt.Errorf("dataplane：分区游标无效")
		}
		return c.Offset, &c, nil
	}
	n, err := strconv.Atoi(cursor)
	if err != nil || n < 0 {
		return 0, nil, fmt.Errorf("dataplane：分区游标无效")
	}
	return n, nil, nil
}

func findStartAfterAnchor(section string, items []map[string]any, cur *sectionPageCursor) int {
	if cur == nil {
		return 0
	}
	if cur.LastID != "" {
		for idx, it := range items {
			_, id, _ := sectionItemIdentity(section, it)
			if id == cur.LastID {
				return idx + 1
			}
		}
	}
	if cur.LastKey != "" && len(items) > 1 {
		firstKey, _, _ := sectionItemIdentity(section, items[0])
		lastKey, _, _ := sectionItemIdentity(section, items[len(items)-1])
		descending := firstKey > lastKey
		for idx, it := range items {
			k, id, _ := sectionItemIdentity(section, it)
			if k == "" {
				continue
			}
			if descending {
				if k < cur.LastKey || (k == cur.LastKey && cur.LastID != "" && id > cur.LastID) {
					return idx
				}
			} else {
				if k > cur.LastKey || (k == cur.LastKey && cur.LastID != "" && id > cur.LastID) {
					return idx
				}
			}
		}
	}
	return min(cur.Offset, len(items))
}

// pageStable 对确定性集合分页，同时返回数字偏移游标 nextOffset（兼容数据平面单测）与绑定版本摘要和末项锚点的 AnchorNext（由 BFF 签名封存）。
func pageStable(section string, items []map[string]any, cursor, anchorCursor string, limit int) (out []map[string]any, nextOffset string, nextAnchor string, err error) {
	if limit < 1 {
		limit = 1
	}
	snapDigest := sectionItemsDigest(section, items)
	rawCur := anchorCursor
	if rawCur == "" {
		rawCur = cursor
	}
	offset, v2, err := decodeSectionPageCursor(rawCur)
	if err != nil {
		return nil, "", "", err
	}
	start := 0
	if v2 != nil {
		if v2.Digest == snapDigest && v2.Offset <= len(items) {
			start = v2.Offset
		} else {
			start = findStartAfterAnchor(section, items, v2)
		}
	} else {
		if offset > len(items) {
			return nil, "", "", fmt.Errorf("dataplane：分区游标无效")
		}
		start = offset
	}
	end := min(start+limit, len(items))
	out = make([]map[string]any, end-start)
	copy(out, items[start:end])
	if end >= len(items) || end == start {
		return out, "", "", nil
	}
	lastKey, lastID, _ := sectionItemIdentity(section, items[end-1])
	nextAnchor, err = encodeSectionPageCursor(sectionPageCursor{
		Digest:  snapDigest,
		Offset:  end,
		LastKey: lastKey,
		LastID:  lastID,
	})
	if err != nil {
		return nil, "", "", err
	}
	return out, strconv.Itoa(end), nextAnchor, nil
}
