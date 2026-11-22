// Package migrations owns research database (res) migrations.
package migrations

import "embed"

//go:embed *.sql
var FS embed.FS
