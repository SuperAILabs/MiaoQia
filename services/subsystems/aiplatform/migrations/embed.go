// Package migrations 是 ai-platform 数据库（aip）的迁移。
package migrations

import "embed"

//go:embed *.sql
var FS embed.FS
